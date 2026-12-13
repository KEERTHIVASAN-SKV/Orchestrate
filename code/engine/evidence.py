"""Case evidence retrieval with the `as_of` cutoff applied.

Cutoff rules (inferred from the brief and the worked samples):
* outcome / secondary reports, A/B rows and video segments are visible only when
  ``reported_on <= as_of``;
* an ad limit is *in force* when ``reported_on <= as_of`` and ``effective_on <= as_of``.
  Limits announced by the cutoff but effective later are returned as ``upcoming``;
* a report is *pending* when ``settles_on`` is set and the count/numerator is null.

Snapshots: several reports can exist for the same (delivery, event|metric). The
latest visible *authoritative* snapshot is selected. Definitions that describe a
dashboard export, placeholder, planning attribution or provisional rows never
replace a signed/plain report (they are kept and flagged ``authoritative=False``).
"""
from __future__ import annotations

import re
from collections import defaultdict

from . import loaders as L

NON_AUTHORITATIVE = re.compile(r"dashboard|placeholder|planning|provisional", re.I)


def is_authoritative(definition: str | None) -> bool:
    return not (definition and NON_AUTHORITATIVE.search(definition))


def _visible(rows, as_of, field="reported_on"):
    return [dict(r) for r in rows if r[field] <= as_of]


def _mark_outcome(r: dict, as_of: str) -> dict:
    r["pending"] = r["settles_on"] is not None and r["count"] is None
    r["authoritative"] = is_authoritative(r.get("measurement_definition"))
    return r


def _mark_secondary(r: dict) -> dict:
    r["pending"] = r["settles_on"] is not None and r["numerator"] is None
    return r


def select_snapshots(rows: list[dict], key_fields: tuple[str, ...]) -> list[dict]:
    """Flag each row ``selected`` (the one to compute with) or ``superseded``."""
    groups = defaultdict(list)
    for r in rows:
        groups[tuple(r[k] for k in key_fields)].append(r)
    for grp in groups.values():
        grp.sort(key=lambda r: (r["reported_on"], r["report_id"]))
        auth = [r for r in grp if r.get("authoritative", True)]
        chosen = (auth or grp)[-1]
        for r in grp:
            r["selected"] = r is chosen
            r["superseded_by"] = None if r is chosen else chosen["report_id"]
    return rows


def evidence(case_id: str) -> dict:
    """Everything visible for ``case_id`` at its ``as_of`` cutoff."""
    req = L.request(case_id)
    ix = L.idx()
    as_of = req["as_of"]
    campaign = req["campaign_id"]

    scopes = [dict(s) for s in ix["scopes_by_case"].get(case_id, [])]
    scope_ids = {s["scope_id"] for s in scopes}

    client_del = [dict(d, role="client") for sid in scope_ids
                  for d in ix["deliveries_by_scope"].get(sid, [])]
    peer_ads = [a for a in ix["ads_by_campaign"].get(campaign, []) if a["ad_source"] == "peer"]
    peer_del = [dict(d, role="peer") for a in peer_ads
                for d in ix["deliveries_by_ad"].get(a["ad_id"], [])]
    for d in client_del + peer_del:
        d["delivered_by_cutoff"] = d["delivery_date"] <= as_of
    deliveries = sorted(client_del + peer_del, key=lambda d: d["delivery_id"])
    del_ids = [d["delivery_id"] for d in deliveries]
    peer_scope_ids = {d["scope_id"] for d in peer_del}

    outcomes, secondary, hidden = [], [], {"outcome_reports": 0, "secondary_reports": 0,
                                           "ab_tests": 0, "ad_limits": 0, "video_segments": 0}
    for did in del_ids:
        rows = ix["outcomes_by_delivery"].get(did, [])
        vis = _visible(rows, as_of)
        hidden["outcome_reports"] += len(rows) - len(vis)
        outcomes += [_mark_outcome(r, as_of) for r in vis]
        rows = ix["secondary_by_delivery"].get(did, [])
        vis = _visible(rows, as_of)
        hidden["secondary_reports"] += len(rows) - len(vis)
        secondary += [_mark_secondary(r) for r in vis]
    for r in outcomes:
        r["is_success_event"] = r["event"] == req["success_event"] and r["stage"] == "outcome"
    for r in secondary:
        r["is_secondary_metric"] = r["metric"] == req["secondary_metric"]
    select_snapshots(outcomes, ("delivery_id", "event"))
    select_snapshots(secondary, ("delivery_id", "metric"))

    ab_rows = []
    for did in del_ids:
        rows = ix["ab_by_delivery"].get(did, [])
        vis = _visible(rows, as_of)
        hidden["ab_tests"] += len(rows) - len(vis)
        ab_rows += vis
    comparisons = defaultdict(lambda: defaultdict(list))
    for r in ab_rows:
        comparisons[r["comparison_id"]][r["arm_id"]].append(r)
    ab_tests = [{"comparison_id": cid,
                 "arms": [{"arm_id": aid, "delivery_ids": sorted(x["delivery_id"] for x in rs),
                           "rows": rs} for aid, rs in sorted(arms.items())]}
                for cid, arms in sorted(comparisons.items())]

    limits, upcoming = [], []
    for sid in sorted(scope_ids):
        for r in ix["limits_by_scope"].get(sid, []):
            if r["reported_on"] > as_of:
                hidden["ad_limits"] += 1
            elif r["effective_on"] > as_of:
                upcoming.append(dict(r))
            else:
                limits.append(dict(r))

    segments = []
    for did in del_ids:
        rows = ix["segments_by_delivery"].get(did, [])
        vis = _visible(rows, as_of)
        hidden["video_segments"] += len(rows) - len(vis)
        segments += vis

    ad_ids = sorted({d["ad_id"] for d in deliveries} |
                    {r["ad_id"] for r in limits + upcoming})
    ads = [dict(ix["ad"][a]) for a in ad_ids if a in ix["ad"]]

    return {
        "case_id": case_id,
        "request": req,
        "as_of": as_of,
        "brief": L.brief(campaign),
        "scopes": sorted(scopes, key=lambda s: s["scope_id"]),
        "peer_scopes": [dict(ix["scope"][s]) for s in sorted(peer_scope_ids)],
        "ads": ads,
        "campaign_ads": [dict(a) for a in ix["ads_by_campaign"].get(campaign, [])
                         if a["ad_source"] == "campaign"],
        "deliveries": deliveries,
        "outcome_reports": outcomes,
        "secondary_reports": secondary,
        "pending_reports": [r["report_id"] for r in outcomes + secondary
                            if r["pending"] and r["selected"]],
        "ab_tests": ab_tests,
        "ad_limits": limits,
        "upcoming_ad_limits": upcoming,
        "video_segments": segments,
        "hidden_after_cutoff": hidden,
    }
