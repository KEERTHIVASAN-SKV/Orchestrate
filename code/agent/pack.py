"""Compact, JSON-serialisable evidence pack for one case (everything comes from code/engine)."""
from __future__ import annotations

from collections import defaultdict

from engine import ab_arm_metrics, case_caps, evidence, max_allocation, metrics_table
from engine import loaders as L


def ms_to_ts(ms: int) -> str:
    """3000 -> '00:03', 7800 -> '00:07.8', 10005 -> '00:10.005'."""
    m, rem = divmod(ms, 60000)
    s, frac = divmod(rem, 1000)
    tail = f".{frac:03d}".rstrip("0") if frac else ""
    return f"{m:02d}:{s:02d}{tail}"


def media_paths(ad: dict) -> list[str]:
    return [p.strip() for p in (ad.get("media_path") or "").splitlines() if p.strip()]


def media_kind(ad: dict) -> str:
    paths = media_paths(ad)
    if not paths:
        return "text_only"
    if all(p.lower().endswith(".mp4") for p in paths):
        return "video"
    return "image_carousel" if len(paths) > 1 else "image"


def _metric_view(m: dict, keys) -> dict:
    return {k: m[k] for k in keys if m.get(k) not in (None, [], "")}


def build(case_id: str) -> dict:
    """Return {"pack": <dict sent to the model>, "ev", "caps", "table", "arms"}."""
    ev = evidence(case_id)
    caps = case_caps(case_id, ev)
    table = metrics_table(ev, eligible_only=False)
    arms = ab_arm_metrics(ev)
    req = ev["request"]
    dels = {d["delivery_id"]: d for d in ev["deliveries"]}
    scopes = {s["scope_id"]: s for s in ev["scopes"] + ev["peer_scopes"]}

    funnel = defaultdict(dict)
    report_notes = []
    for r in ev["outcome_reports"]:
        if r["selected"] and r["stage"] == "funnel":
            funnel[r["delivery_id"]][r["event"]] = r["count"]
        if r.get("measurement_definition") or not r["selected"]:
            report_notes.append({k: v for k, v in {
                "report_id": r["report_id"], "delivery_id": r["delivery_id"], "event": r["event"],
                "stage": r["stage"], "count": r["count"], "reported_on": r["reported_on"],
                "settles_on": r["settles_on"], "definition": r.get("measurement_definition"),
                "used": r["selected"], "superseded_by": r["superseded_by"],
                "authoritative": r["authoritative"]}.items() if v is not None})

    candidates = []
    for row in table:
        sid, ad = row["scope_id"], row["ad_variant_id"]
        entry = caps["ad_scope"].get((ad, sid), {})
        fn = defaultdict(int)
        imps = clicks = 0
        for did in row["delivery_ids"]:
            imps += dels[did]["impressions"]
            clicks += dels[did]["clicks"]
            for k, v in funnel.get(did, {}).items():
                fn[k] += v
        p, s = row["primary"], row["secondary"]
        candidates.append({
            "ad_variant_id": ad, "scope_id": sid, "eligible": bool(row["eligible"]),
            "max_allocation_usd": max_allocation(caps, ad, sid),
            "limit_id": entry.get("limit_id"),
            "delivery_ids": row["delivery_ids"],
            "delivery_dates": sorted({dels[d]["delivery_date"] for d in row["delivery_ids"]}),
            "impressions": imps, "clicks": clicks, "funnel": dict(fn),
            "primary": _metric_view(p, ("name", "value", "status", "spend_usd", "qualifying_outcomes",
                                        "report_ids", "pending_report_ids")),
            "secondary": _metric_view(s, ("value", "status", "numerator", "denominator", "meets_limit",
                                          "window_days", "report_ids", "settles_on", "settles_by_deadline")),
        })

    limits = []
    in_force = {(e["scope_id"], e["ad_variant_id"]): e["limit_id"] for e in caps["ad_scope"].values() if e["limit_id"]}
    for r in ev["ad_limits"]:
        limits.append({"limit_id": r["limit_id"], "ad_id": r["ad_id"], "scope_id": r["scope_id"],
                       "max_spend_usd": r["max_spend_usd"], "remaining_capacity": r["remaining_capacity"],
                       "effective_on": r["effective_on"], "status": "in_force" if in_force.get((r["scope_id"], r["ad_id"])) == r["limit_id"] else "superseded",
                       "reason": r["reason"]})
    for r in ev["upcoming_ad_limits"]:
        limits.append({"limit_id": r["limit_id"], "ad_id": r["ad_id"], "scope_id": r["scope_id"],
                       "max_spend_usd": r["max_spend_usd"], "remaining_capacity": r["remaining_capacity"],
                       "effective_on": r["effective_on"], "status": "upcoming_not_in_force", "reason": r["reason"]})

    ab = []
    for cmp_ in arms:
        rows = next(c for c in ev["ab_tests"] if c["comparison_id"] == cmp_["comparison_id"])["arms"]
        ab.append({"comparison_id": cmp_["comparison_id"], "reported_on": rows[0]["rows"][0]["reported_on"],
                   "arms": [{"arm_id": a["arm_id"], "ad_ids": a["ad_ids"], "scope_ids": a["scope_ids"],
                             "delivery_ids": a["delivery_ids"],
                             "changed_element": raw["rows"][0]["changed_element"],
                             "held_fixed": raw["rows"][0]["held_fixed"],
                             "assignment_method": raw["rows"][0]["assignment_method"],
                             "primary": _metric_view(a["primary"], ("value", "status", "spend_usd", "qualifying_outcomes")),
                             "secondary": _metric_view(a["secondary"], ("value", "status", "numerator", "denominator", "meets_limit", "settles_on"))}
                            for a, raw in zip(cmp_["arms"], rows)]})

    seg_by_del = defaultdict(list)
    for s in sorted(ev["video_segments"], key=lambda x: (x["delivery_id"], x["segment_start_ms"])):
        seg_by_del[s["delivery_id"]].append({
            "segment_report_id": s["segment_report_id"],
            "window": f"{ms_to_ts(s['segment_start_ms'])}–{ms_to_ts(s['segment_end_ms'])}",
            "start_ms": s["segment_start_ms"], "end_ms": s["segment_end_ms"],
            "playbacks_at_start": s["playbacks_at_start"], "playbacks_at_end": s["playbacks_at_end"],
            "cta_clicks": s["cta_clicks"]})
    segments = [{"delivery_id": d, "ad_id": dels[d]["ad_id"], "scope_id": dels[d]["scope_id"], "segments": v}
                for d, v in seg_by_del.items()]

    ads = []
    for a in ev["ads"] + [x for x in ev["campaign_ads"] if x["ad_id"] not in {y["ad_id"] for y in ev["ads"]}]:
        ads.append({"ad_id": a["ad_id"], "source": a["ad_source"], "brand": a["brand"], "copy": a["ad_copy"],
                    "cta": a["cta"], "media": media_kind(a), "media_files": len(media_paths(a)),
                    "delivered_in_case": any(d["ad_id"] == a["ad_id"] for d in ev["deliveries"])})

    peers = []
    for d in ev["deliveries"]:
        if d["role"] != "peer":
            continue
        sc = scopes.get(d["scope_id"], {})
        reps = [{"report_id": r["report_id"], "event": r["event"], "stage": r["stage"], "count": r["count"],
                 "definition": r.get("measurement_definition"), "reported_on": r["reported_on"]}
                for r in ev["outcome_reports"] if r["delivery_id"] == d["delivery_id"] and r["selected"]]
        sec = [{"report_id": r["report_id"], "metric": r["metric"], "numerator": r["numerator"],
                "denominator": r["denominator"], "window_days": r["window_days"]}
               for r in ev["secondary_reports"] if r["delivery_id"] == d["delivery_id"] and r["selected"]]
        peers.append({"delivery_id": d["delivery_id"], "ad_id": d["ad_id"], "scope_id": d["scope_id"],
                      "market": f"{sc.get('country')}/{sc.get('region')}", "audience": sc.get("audience"),
                      "channel": sc.get("channel"), "delivery_date": d["delivery_date"], "spend_usd": d["spend_usd"],
                      "impressions": d["impressions"], "clicks": d["clicks"], "outcome_reports": reps,
                      "secondary_reports": sec})

    pack = {
        "request": {k: req.get(k) for k in ("case_id", "campaign_id", "question", "as_of", "decision_deadline",
                                            "budget_usd", "objective", "success_event", "outcome_value_usd",
                                            "incentive_cost_usd", "secondary_metric", "secondary_operator",
                                            "secondary_limit_pct")},
        "brief": (ev["brief"] or {}).get("text"),
        "scopes": [{k: s.get(k) for k in ("scope_id", "eligible", "max_spend_usd", "country", "region", "audience",
                                          "platform", "channel", "device", "os", "language", "age_band")}
                   for s in ev["scopes"]],
        "candidates": candidates,
        "ad_limits": limits,
        "ab_tests": ab,
        "ads": ads,
        "video_segments": segments,
        "peer_deliveries": peers,
        "report_notes": report_notes,
        "pending_report_ids": ev["pending_reports"],
        "records_hidden_after_cutoff": ev["hidden_after_cutoff"],
    }
    return {"pack": pack, "ev": ev, "caps": caps, "table": table, "arms": arms}
