"""Deterministic checks for one output.csv row.

``validate_output(row)`` returns ``{"case_id", "ok", "errors", "warnings"}``.
Errors break the published contract or a hard client limit (schema, budget
reconciliation, eligibility, caps). Warnings flag values that disagree with the
engine's recomputation from the evidence visible at ``as_of``.
"""
from __future__ import annotations

import json
from collections import defaultdict

from . import loaders as L
from .caps import case_caps, max_allocation
from .evidence import evidence as get_evidence
from .metrics import ab_arm_metrics, meets, metrics_table, primary_metric, secondary_metric
from fractions import Fraction

HEADER = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]
JSON_COLS = [c for c in HEADER if c.endswith("_json")]
STATUSES = {"confirmed", "pending", "unavailable", "partial_window", "projected"}
TOL = 0.011  # cents tolerance for money reconciliation / rounding


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _close(a, b, tol=TOL):
    return a is not None and b is not None and abs(float(a) - float(b)) <= tol


def _scope_id(obj):
    sc = obj.get("scope")
    if isinstance(sc, dict):
        return sc.get("scope_id")
    return sc if isinstance(sc, str) else None


def validate_output(row: dict, ev: dict | None = None) -> dict:
    errors, warnings = [], []
    E = lambda code, msg: errors.append({"code": code, "msg": msg})
    W = lambda code, msg: warnings.append({"code": code, "msg": msg})

    missing_cols = [c for c in HEADER if c not in row]
    if missing_cols:
        E("schema.columns", f"missing columns {missing_cols}")
    extra = [c for c in row if c not in HEADER]
    if extra:
        E("schema.columns", f"unexpected columns {extra}")
    case_id = row.get("case_id")
    try:
        req = L.request(case_id)
    except KeyError:
        E("schema.case_id", f"unknown case_id {case_id!r}")
        return {"case_id": case_id, "ok": False, "errors": errors, "warnings": warnings}

    parsed = {}
    for col in JSON_COLS:
        raw = row.get(col)
        try:
            val = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, json.JSONDecodeError) as exc:
            E("schema.json", f"{col} is not valid JSON: {exc}")
            continue
        if not isinstance(val, list) or not all(isinstance(x, dict) for x in val):
            E("schema.json", f"{col} must be an array of objects")
            continue
        if isinstance(raw, str) and "\n" in raw:
            E("schema.json", f"{col} must be single-line JSON")
        parsed[col] = val
    if not str(row.get("rationale") or "").strip():
        E("schema.rationale", "rationale is empty")

    ev = ev or get_evidence(case_id)
    caps = case_caps(case_id, ev)
    budget = req["budget_usd"]
    case_ads = {a["ad_id"] for a in ev["campaign_ads"]}

    # ------------------------------------------------------------ allocations
    total = 0.0
    per_scope = defaultdict(float)
    for i, a in enumerate(parsed.get("allocations_json", [])):
        ad, sid, amt = a.get("ad_variant_id"), _scope_id(a), a.get("allocation_usd")
        tag = f"allocations[{i}] {ad}@{sid}"
        if not isinstance(ad, str) or not isinstance(sid, str):
            E("schema.allocation", f"{tag}: needs ad_variant_id and scope.scope_id")
            continue
        if not _is_num(amt) or amt < 0:
            E("schema.allocation", f"{tag}: allocation_usd must be a non-negative number")
            continue
        total += amt
        per_scope[sid] += amt
        sc = caps["scopes"].get(sid)
        if sc is None:
            E("eligibility.scope_case", f"{tag}: scope does not belong to {case_id}")
        elif not sc["eligible"]:
            E("eligibility.scope", f"{tag}: scope is not eligible")
        if ad not in case_ads:
            E("eligibility.ad", f"{tag}: ad is not a client ad of {req['campaign_id']}")
        cap = max_allocation(caps, ad, sid)
        if amt > cap + TOL:
            E("caps.ad_limit", f"{tag}: ${amt} exceeds cap ${cap}")
        entry = caps["ad_scope"].get((ad, sid))
        if entry and entry["capacity_spend_usd"] is not None and amt > entry["capacity_spend_usd"] + TOL:
            W("caps.capacity", f"{tag}: ${amt} exceeds remaining_capacity x observed CPO "
                               f"(${entry['capacity_spend_usd']}, {entry['limit_id']})")
        if entry is None or not entry["has_delivery_history"]:
            W("evidence.no_history", f"{tag}: no delivery history for this ad in this scope")
    for sid, amt in per_scope.items():
        sc = caps["scopes"].get(sid)
        if sc and sc["max_spend_usd"] is not None and amt > sc["max_spend_usd"] + TOL:
            E("caps.scope", f"{sid}: total ${amt} exceeds scope max ${sc['max_spend_usd']}")
    un = row.get("unallocated_budget_usd")
    try:
        un_v = float(un) if un not in (None, "") else None
    except (TypeError, ValueError):
        un_v = None
    if un_v is None:
        E("schema.unallocated", f"unallocated_budget_usd not numeric: {un!r}")
    elif budget is not None:
        if total > budget + TOL:
            E("budget.over", f"allocations ${total} exceed budget ${budget}")
        if not _close(budget - total, un_v):
            E("budget.reconcile", f"budget ${budget} - allocated ${total} = ${round(budget - total, 2)}, "
                                  f"reported unallocated ${un_v}")
        if un_v < -TOL:
            E("budget.negative", "unallocated budget is negative")

    # ------------------------------------------------------- decision metrics
    groups = {(r["ad_variant_id"], r["scope_id"]): r for r in metrics_table(ev, eligible_only=False)}
    for i, m in enumerate(parsed.get("decision_metrics_json", [])):
        ad, sid = m.get("ad_variant_id"), _scope_id(m)
        tag = f"decision_metrics[{i}] {ad}@{sid}"
        for part in ("primary", "secondary"):
            obj = m.get(part)
            if not isinstance(obj, dict):
                E("schema.metric", f"{tag}: {part} object missing")
                continue
            for k in ("name", "value", "unit", "status"):
                if k not in obj:
                    E("schema.metric", f"{tag}: {part}.{k} missing")
            st = obj.get("status")
            if st not in STATUSES:
                E("schema.metric", f"{tag}: {part}.status {st!r} not in {sorted(STATUSES)}")
            if st in ("pending", "unavailable") and obj.get("value") is not None:
                E("schema.metric", f"{tag}: {part} is {st} but value is not null")
            if st == "confirmed" and obj.get("value") is None:
                E("schema.metric", f"{tag}: {part} is confirmed but value is null")
        sec = m.get("secondary") if isinstance(m.get("secondary"), dict) else {}
        for k in ("operator", "limit", "meets_limit"):
            if k not in sec:
                E("schema.metric", f"{tag}: secondary.{k} missing")
        if sec:
            if sec.get("name") != req["secondary_metric"]:
                W("metric.secondary_name", f"{tag}: secondary {sec.get('name')!r} != {req['secondary_metric']!r}")
            if sec.get("operator") != req["secondary_operator"] or not _close(sec.get("limit"), req["secondary_limit_pct"], 1e-9):
                E("metric.secondary_limit", f"{tag}: limit {sec.get('operator')} {sec.get('limit')} != request "
                                            f"{req['secondary_operator']} {req['secondary_limit_pct']}")
            v = sec.get("value")
            if _is_num(v) and sec.get("status") == "confirmed":
                exp = meets(Fraction(str(v)), req["secondary_operator"], req["secondary_limit_pct"])
                if sec.get("meets_limit") is not exp and not _borderline(v, req["secondary_limit_pct"]):
                    E("metric.meets_limit", f"{tag}: meets_limit={sec.get('meets_limit')} but {v} "
                                            f"{req['secondary_operator']} {req['secondary_limit_pct']} is {exp}")
            elif sec.get("status") in ("pending", "unavailable") and sec.get("meets_limit") is not None:
                E("metric.meets_limit", f"{tag}: meets_limit must be null when secondary is {sec.get('status')}")
        # recomputation
        g = groups.get((ad, sid))
        if g is None:
            W("metric.no_records", f"{tag}: no client deliveries for this ad in this scope")
            continue
        _cmp_metric(W, tag, "primary", m.get("primary") or {}, g["primary"])
        _cmp_metric(W, tag, "secondary", sec, g["secondary"])
        if "spend_usd" in m and not _close(m["spend_usd"], g["primary"]["spend_usd"]):
            W("metric.spend", f"{tag}: spend_usd {m['spend_usd']} != pooled {g['primary']['spend_usd']}")
        if "qualifying_outcomes" in m and m["qualifying_outcomes"] != g["primary"]["qualifying_outcomes"]:
            W("metric.outcomes", f"{tag}: qualifying_outcomes {m['qualifying_outcomes']} != "
                                 f"{g['primary']['qualifying_outcomes']}")

    # ----------------------------------------------------------- comparisons
    visible = {c["comparison_id"]: {a["arm_id"] for a in c["arms"]} for c in ev["ab_tests"]}
    for i, c in enumerate(parsed.get("comparisons_json", [])):
        tag = f"comparisons[{i}]"
        for k in ("arms", "varied", "held_fixed"):
            v = c.get(k)
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                E("schema.comparison", f"{tag}: {k} must be a list of strings")
        st = c.get("status")
        if st == "analyzed":
            cid = c.get("comparison_id")
            if cid not in visible:
                E("comparison.unknown", f"{tag}: {cid!r} is not a comparison visible for {case_id} by {ev['as_of']}")
            elif set(c.get("arms") or []) - visible[cid]:
                E("comparison.arms", f"{tag}: arms {c.get('arms')} not in {sorted(visible[cid])}")
            if not c.get("finding"):
                E("schema.comparison", f"{tag}: analyzed comparison needs a finding")
        elif st == "proposed":
            if c.get("comparison_id") is not None:
                E("schema.comparison", f"{tag}: proposed comparison_id must be null")
            if not c.get("decision_rule"):
                E("schema.comparison", f"{tag}: proposed comparison needs a decision_rule")
            if "estimated_cost_usd" in c and "available_for_test_usd" in c and "fits_budget" in c:
                ec, av = c["estimated_cost_usd"], c["available_for_test_usd"]
                if _is_num(ec) and _is_num(av) and c["fits_budget"] is not (ec <= av + TOL):
                    E("comparison.fits_budget", f"{tag}: fits_budget={c['fits_budget']} but cost {ec} vs available {av}")
                if _is_num(av) and un_v is not None and not _close(av, un_v):
                    W("comparison.available", f"{tag}: available_for_test_usd {av} != unallocated {un_v}")
        else:
            E("schema.comparison", f"{tag}: status must be analyzed or proposed, got {st!r}")

    # ------------------------------------------------- creative recommendations
    for i, cr in enumerate(parsed.get("creative_recommendations_json", [])):
        tag = f"creative_recommendations[{i}]"
        if "ad_variant_id" not in cr:
            E("schema.creative", f"{tag}: ad_variant_id missing (use null for a new idea)")
        elif cr["ad_variant_id"] is not None and cr["ad_variant_id"] not in L.idx()["ad"]:
            E("schema.creative", f"{tag}: unknown ad {cr['ad_variant_id']!r}")
        for k in ("element", "proposed_change"):
            if not cr.get(k):
                E("schema.creative", f"{tag}: {k} missing")

    # ------------------------------------------------------- evidence refs
    known = L.known_source_ids()
    visible_reports = {r["report_id"] for r in ev["outcome_reports"] + ev["secondary_reports"]}
    all_reports = {r["report_id"] for r in L.load_outcome_reports()} | {r["report_id"] for r in L.load_secondary_reports()}
    for i, e in enumerate(parsed.get("evidence_refs_json", [])):
        sid = e.get("source_id")
        if not sid or not e.get("detail"):
            E("schema.evidence", f"evidence_refs[{i}]: needs source_id and detail")
        elif sid not in known:
            E("evidence.unknown", f"evidence_refs[{i}]: unknown source_id {sid!r}")
        elif sid in all_reports and sid not in visible_reports:
            E("evidence.cutoff", f"evidence_refs[{i}]: {sid} is not visible for {case_id} at {ev['as_of']}")
    return {"case_id": case_id, "ok": not errors, "errors": errors, "warnings": warnings}


def _borderline(v, limit):
    return abs(float(v) - float(limit)) < 0.006


def _cmp_metric(W, tag, part, got: dict, exp: dict):
    if got.get("status") != exp["status"]:
        W(f"metric.{part}_status", f"{tag}: {part} status {got.get('status')!r} != engine {exp['status']!r}")
    gv, xv = got.get("value"), exp["value"]
    if (gv is None) != (xv is None) or (gv is not None and not _close(gv, xv, 0.0051 + 1e-9)):
        W(f"metric.{part}_value", f"{tag}: {part} value {gv} != engine {xv}")
