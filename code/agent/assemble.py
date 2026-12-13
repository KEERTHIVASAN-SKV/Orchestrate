"""Build an output.csv row. Metrics, evidence refs and A/B findings come from the engine only."""
from __future__ import annotations

import json
import re
from datetime import date, timedelta

from engine import loaders as L

from . import abtext
from .planner import money

TS = re.compile(r"(\d{1,2}):(\d{2}(?:\.\d+)?)")


def _usd(v):
    return "n/a" if v is None else f"${v:,.2f}".replace(".00", "")


def _pct(v):
    return "n/a" if v is None else f"{v:g}%"


def _scope_label(bundle, sid):
    s = bundle["caps"]["scopes"].get(sid) or {}
    return f"{s.get('region') or sid} ({sid})"


# ------------------------------------------------------------ decision metrics
def decision_metrics(bundle: dict, allocations: list[dict]) -> list[dict]:
    req = bundle["ev"]["request"]
    funded = [(a["ad_variant_id"], a["scope_id"]) for a in allocations]
    rows = [r for r in bundle["table"] if r["eligible"]]
    rows.sort(key=lambda r: (funded.index((r["ad_variant_id"], r["scope_id"]))
                             if (r["ad_variant_id"], r["scope_id"]) in funded else len(funded),
                             r["scope_id"], r["ad_variant_id"]))
    out = []
    for r in rows:
        p, s = r["primary"], r["secondary"]
        out.append({
            "ad_variant_id": r["ad_variant_id"], "scope": {"scope_id": r["scope_id"]},
            "spend_usd": p["spend_usd"], "qualifying_outcomes": p["qualifying_outcomes"],
            "primary": {"name": p["name"], "value": p["value"], "unit": p["unit"], "status": p["status"]},
            "secondary": {"name": s["name"], "value": s["value"], "unit": "percent", "status": s["status"],
                          "numerator": s["numerator"], "denominator": s["denominator"],
                          "operator": req["secondary_operator"], "limit": req["secondary_limit_pct"],
                          "meets_limit": s["meets_limit"]},
        })
    return out


# ------------------------------------------------------- analyzed comparisons
def _arm_rows(bundle, cid):
    cmp_ = next(c for c in bundle["ev"]["ab_tests"] if c["comparison_id"] == cid)
    return [r for a in cmp_["arms"] for r in a["rows"]]


def _arm_ads(bundle, arm):
    ix = L.idx()
    return [ix["ad"].get(a) for a in arm["ad_ids"]]


def analyzed_comparisons(bundle: dict) -> list[dict]:
    req = bundle["ev"]["request"]
    out = []
    for cmp_ in bundle["arms"]:
        cid = cmp_["comparison_id"]
        rows = _arm_rows(bundle, cid)
        arm_ads = [(_arm_ads(bundle, a) or [None])[0] for a in cmp_["arms"]]
        varied = abtext.varied(rows, arm_ads)
        parts, passing, pending = [], [], []
        for a in cmp_["arms"]:
            p, s = a["primary"], a["secondary"]
            pooled = f" pooled over {'+'.join(a['delivery_ids'])}" if len(a["delivery_ids"]) > 1 else ""
            if p["name"] == "cost_per_outcome":
                pm = f"{_usd(p['value'])} per outcome ({p['qualifying_outcomes']} outcomes on {_usd(p['spend_usd'])}{pooled})"
            elif p["name"] == "net_value":
                pm = f"net value {_usd(p['value'])} ({p['qualifying_outcomes']} outcomes on {_usd(p['spend_usd'])}{pooled})"
            else:
                pm = f"{p['qualifying_outcomes']} outcomes on {_usd(p['spend_usd'])}{pooled}"
            if p["status"] != "confirmed":
                pm = f"primary {p['status']}"
            if s["status"] == "confirmed":
                sm = (f"{s['name']} {_pct(s['value'])} ({s['numerator']}/{s['denominator']}) "
                      f"{'meets' if s['meets_limit'] else 'misses'} {req['secondary_operator']}{req['secondary_limit_pct']:g}%")
                if s["meets_limit"]:
                    passing.append(a["arm_id"])
            else:
                sm = f"{s['name']} {s['status']}" + (f" until {s['settles_on']}" if s.get("settles_on") else "")
                pending.append(a["arm_id"])
            parts.append(f"{a['arm_id']} ({', '.join(a['ad_ids'])} in {', '.join(a['scope_ids'])}): {pm}; {sm}.")
        isolates = len([v for v in varied if not v.startswith("no catalog difference")]) == 1
        tail = [f"Arms meeting the secondary limit: {', '.join(passing) or 'none'}."]
        if pending:
            tail.append(f"Pending: {', '.join(pending)}.")
        if not isolates:
            tail.append("More than one element changed or the change is not identifiable, so credit the full ad rather than one element.")
        out.append({
            "status": "analyzed", "comparison_id": cid, "arms": [a["arm_id"] for a in cmp_["arms"]],
            "varied": varied, "held_fixed": abtext.held_fixed(rows),
            "finding": " ".join(parts + tail),
            "arm_results": [{"arm_id": a["arm_id"], "ad_ids": a["ad_ids"], "delivery_ids": a["delivery_ids"],
                             "spend_usd": a["primary"]["spend_usd"],
                             "qualifying_outcomes": a["primary"]["qualifying_outcomes"],
                             "primary": {"name": a["primary"]["name"], "value": a["primary"]["value"],
                                         "status": a["primary"]["status"]},
                             "secondary": {"value": a["secondary"]["value"], "status": a["secondary"]["status"],
                                           "numerator": a["secondary"]["numerator"],
                                           "denominator": a["secondary"]["denominator"],
                                           "meets_limit": a["secondary"]["meets_limit"]}}
                            for a in cmp_["arms"]],
        })
    return out


# -------------------------------------------------------- proposed comparisons
def _d(s):
    try:
        return date.fromisoformat(s) if s else None
    except (TypeError, ValueError):
        return None


def proposed_comparisons(model_cmps: list[dict], unallocated: float) -> tuple[list[dict], list[str]]:
    out, notes = [], []
    for c in model_cmps or []:
        item = {"status": "proposed", "comparison_id": None,
                "arms": [str(x) for x in c.get("arms") or []][:4],
                "varied": [str(x) for x in c.get("varied") or []],
                "held_fixed": [str(x) for x in c.get("held_fixed") or []],
                "decision_rule": str(c.get("decision_rule") or "").strip()}
        per_arm, fees = c.get("per_arm_media_usd"), c.get("fixed_fees_usd")
        n = c.get("n_arms") or len(item["arms"]) or 2
        if isinstance(per_arm, (int, float)):
            est = money(per_arm * n + (fees if isinstance(fees, (int, float)) else 0))
            item.update({"per_arm_media_usd": money(per_arm), "n_arms": n,
                         "fixed_fees_usd": money(fees) if isinstance(fees, (int, float)) else 0,
                         "estimated_cost_usd": est, "available_for_test_usd": money(unallocated),
                         "fits_budget": est <= unallocated + 1e-9})
            if est > unallocated:
                item["shortfall_usd"] = money(est - unallocated)
        start, need = _d(c.get("start_date")), _d(c.get("result_needed_by"))
        dd, rd = c.get("delivery_days"), c.get("review_days")
        if need is not None:
            if start is not None and isinstance(dd, int) and isinstance(rd, int):
                result = start + timedelta(days=dd + rd)
                item.update({"start_date": start.isoformat(), "delivery_days": dd, "review_days": rd,
                             "result_date": result.isoformat(), "result_needed_by": need.isoformat(),
                             "fits_deadline": result <= need})
            else:
                notes.append("deadline given but timing inputs incomplete; fits_deadline omitted")
        if c.get("sample_size_note"):
            item["sample_size_note"] = str(c["sample_size_note"])
        out.append(item)
    return out, notes


# ---------------------------------------------------- creative recommendations
def creative_recommendations(model_crs: list[dict], bundle: dict) -> tuple[list[dict], list[str]]:
    ev = bundle["ev"]
    ads = {a["ad_id"] for a in ev["campaign_ads"]} | {a["ad_id"] for a in ev["ads"]}
    known = L.known_source_ids()
    seg_bounds = {}
    for s in ev["video_segments"]:
        ad = next(d["ad_id"] for d in ev["deliveries"] if d["delivery_id"] == s["delivery_id"])
        lo, hi = seg_bounds.get(ad, (10**9, 0))
        seg_bounds[ad] = (min(lo, s["segment_start_ms"]), max(hi, s["segment_end_ms"]))
    visible = _visible_ids(bundle)
    out, notes = [], []
    for c in model_crs or []:
        ad = c.get("ad_variant_id")
        if ad is not None and ad not in ads:
            notes.append(f"creative rec dropped: unknown ad {ad}")
            continue
        if not c.get("element") or not c.get("proposed_change"):
            notes.append("creative rec dropped: element/proposed_change missing")
            continue
        item = {"ad_variant_id": ad, "element": str(c["element"]), "proposed_change": str(c["proposed_change"]),
                "reference": c.get("reference")}
        if c.get("action"):
            item["action"] = c["action"]
        if c.get("reason"):
            item["reason"] = str(c["reason"])
        sid = c.get("source_id")
        if sid:
            if sid in known and sid in visible:
                item["source_id"] = sid
            else:
                notes.append(f"creative source_id {sid} not visible at cutoff; removed")
        ref = item.get("reference") or ""
        ts = TS.findall(ref)
        if ts and ad in seg_bounds:
            lo, hi = seg_bounds[ad]
            for m, s in ts:
                ms = int(m) * 60000 + float(s) * 1000
                if not (lo <= ms <= hi + 1):
                    notes.append(f"timestamp {m}:{s} for {ad} outside segment range {lo}-{hi} ms")
        out.append(item)
    return out, notes


def _visible_ids(bundle) -> set:
    ev = bundle["ev"]
    ids = {ev["case_id"], ev["request"]["campaign_id"]}
    ids |= {s["scope_id"] for s in ev["scopes"] + ev["peer_scopes"]}
    ids |= {d["delivery_id"] for d in ev["deliveries"]} | {a["ad_id"] for a in ev["ads"] + ev["campaign_ads"]}
    ids |= {r["report_id"] for r in ev["outcome_reports"] + ev["secondary_reports"]}
    ids |= {r["limit_id"] for r in ev["ad_limits"] + ev["upcoming_ad_limits"]}
    ids |= {c["comparison_id"] for c in ev["ab_tests"]} | {s["segment_report_id"] for s in ev["video_segments"]}
    return ids


# --------------------------------------------------------------- evidence refs
def evidence_refs(bundle: dict, allocations: list[dict], crs: list[dict], constraints_log: list[dict]) -> list[dict]:
    ev, caps = bundle["ev"], bundle["caps"]
    req = ev["request"]
    refs, seen = [], set()

    def add(sid, detail):
        if sid and sid not in seen:
            seen.add(sid)
            refs.append({"source_id": sid, "detail": detail})

    add(req["case_id"], f"Budget {_usd(req['budget_usd'])}, objective {req['objective']}, success event "
                        f"{req['success_event']}, {req['secondary_metric']} {req['secondary_operator']} "
                        f"{req['secondary_limit_pct']:g}%, evidence cutoff {req['as_of']}.")
    if ev["brief"]:
        add(req["campaign_id"], f"Campaign brief {ev['brief']['path']}.")
    funded = {(a["ad_variant_id"], a["scope_id"]) for a in allocations}
    for sid, s in sorted(caps["scopes"].items()):
        if s["eligible"]:
            cap = "no scope cap" if s["max_spend_usd"] is None else f"scope cap {_usd(s['max_spend_usd'])}"
            add(sid, f"Eligible {s['region']} / {s['audience']} / {s['channel']}; {cap}.")
        elif any(r["scope_id"] == sid for r in bundle["table"]):
            add(sid, f"Not eligible: {s['region']} / {s['audience']} / {s['channel']}; cannot be funded.")
    rows = sorted([r for r in bundle["table"] if r["eligible"]],
                  key=lambda r: ((r["ad_variant_id"], r["scope_id"]) not in funded, r["scope_id"], r["ad_variant_id"]))
    reps = {r["report_id"]: r for r in ev["outcome_reports"] + ev["secondary_reports"]}
    for r in rows:
        where = f"{r['ad_variant_id']} in {_scope_label(bundle, r['scope_id'])}"
        p, s = r["primary"], r["secondary"]
        for rid in p["report_ids"]:
            x = reps[rid]
            add(rid, f"{where}: {x['count']} {x['event']} (reported {x['reported_on']})." if not x["pending"] else
                f"{where}: {x['event']} pending until {x['settles_on']}.")
        for rid in s["report_ids"]:
            x = reps[rid]
            add(rid, f"{where}: {x['metric']} {x['numerator']}/{x['denominator']} over {x['window_days']} days "
                     f"(reported {x['reported_on']})." if not x["pending"] else
                f"{where}: {x['metric']} pending, settles {x['settles_on']} (decision deadline {req['decision_deadline']}).")
        if (r["ad_variant_id"], r["scope_id"]) in funded:
            for did in r["delivery_ids"]:
                d = next(x for x in ev["deliveries"] if x["delivery_id"] == did)
                add(did, f"{d['ad_id']} ran in {_scope_label(bundle, d['scope_id'])} on {d['delivery_date']}: "
                         f"{_usd(d['spend_usd'])} spend, {d['impressions']:,} impressions, {d['clicks']:,} clicks.")
    for e in caps["ad_scope"].values():
        if e["limit_id"] and (e["scope_eligible"] or (e["ad_variant_id"], e["scope_id"]) in funded):
            add(e["limit_id"], f"{e['ad_variant_id']} in {e['scope_id']} limited to {_usd(e['limit_max_spend_usd'])}"
                               + (f", remaining capacity {e['remaining_capacity']}" if e["remaining_capacity"] is not None else "")
                               + f": {e['limit_reason']}")
    for u in caps["upcoming_limits"]:
        add(u["limit_id"], f"Upcoming limit for {u['ad_id']} in {u['scope_id']} effective {u['effective_on']}; not in force at cutoff.")
    for c in ev["ab_tests"]:
        add(c["comparison_id"], f"Completed comparison with arms {', '.join(a['arm_id'] for a in c['arms'])} "
                                f"(deliveries {', '.join(d for a in c['arms'] for d in a['delivery_ids'])}).")
    segs = {s["segment_report_id"]: s for s in ev["video_segments"]}
    for cr in crs:
        sid = cr.get("source_id")
        if sid in segs:
            s = segs[sid]
            add(sid, f"Segment {s['segment_start_ms']}–{s['segment_end_ms']} ms of {s['delivery_id']}: "
                     f"{s['playbacks_at_start']}→{s['playbacks_at_end']} playbacks, {s['cta_clicks']} CTA clicks.")
        elif sid:
            add(sid, f"Cited for the {cr['element']} recommendation.")
        if cr.get("ad_variant_id"):
            add(cr["ad_variant_id"], f"Creative inspected for the {cr['element']} recommendation.")
    applied = [c for c in constraints_log if c["applied"]]
    if applied:
        refs[0]["detail"] += " Constraints applied from the request text: " + \
            " | ".join(f"{c['kind']} {c['ad_ids'] or ''}{c['scope_ids'] or ''} {_usd(c['max_usd']) if c['max_usd'] is not None else ''}: “{c['quote']}”".replace("  ", " ")
                       for c in applied)
    return refs


def compact(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def row(case_id, allocations, unallocated, dm, crs, cmps, refs, rationale) -> dict:
    return {
        "case_id": case_id,
        "allocations_json": compact([{"ad_variant_id": a["ad_variant_id"], "scope": {"scope_id": a["scope_id"]},
                                      "allocation_usd": money(a["allocation_usd"])} for a in allocations]),
        "unallocated_budget_usd": str(money(unallocated)),
        "decision_metrics_json": compact(dm),
        "creative_recommendations_json": compact(crs),
        "comparisons_json": compact(cmps),
        "evidence_refs_json": compact(refs),
        "rationale": " ".join((rationale or "").split()),
    }
