"""Deterministic per-case checks.

Each check returns {"check", "status": pass|warn|fail|na, "detail"}. Every check recomputes
from the engine and the raw dataset; nothing is taken on trust from the output row or the
trace except what the trace is the only record of (status, inspections, model constraints).
"""
from __future__ import annotations

import json
import re
from datetime import date, timedelta
from functools import lru_cache

from engine import loaders as L
from engine import max_allocation, validate_output

from agent import abtext, planner
from agent.assemble import _visible_ids
from agent.pack import media_kind

TOL = 0.011
TS = re.compile(r"(\d{1,2}):(\d{2}(?:\.\d+)?)")
PRICE_WORDS = re.compile(r"\$\s?\d+(?:\.\d+)?\s*(?:of media\s*)?(?:for each|per|each)\s+arm|per-arm|per arm|"
                         r"one-time|setup is \$|readout setup|fee", re.I)
DEADLINE_WORDS = re.compile(r"report by|ready by|result date|results? (?:by|before)|settle (?:by|before)|"
                            r"in time for|before (?:the )?(?:deadline|readout)", re.I)
TEST_ASK = re.compile(r"\b(propose|recommend|design|draft|sketch|specify|plan)\b[^.]{0,80}\b(test|comparison|experiment)\b|"
                      r"\b(test|experiment)\b[^.]{0,40}\b(next|later|follow-up|follow up)\b", re.I)
CAUSAL = re.compile(r"\b(caused|drove|driven by|thanks to|because of|due to|lifted|responsible for|"
                    r"credit(?:ed)? (?:to|the))\b", re.I)
CAVEAT = re.compile(r"credit the full ad|did not isolate|does not isolate|more than one|both [^.]{1,60} changed|"
                    r"changed (?:both|two)|needs its own test|cannot be (?:credited|identified)|not identifiable", re.I)
NUM = re.compile(r"\d+(?:\.\d+)?")


def C(check, status, detail=""):
    return {"check": check, "status": status, "detail": detail}


def _j(row, col):
    try:
        v = json.loads(row.get(col) or "[]")
        return v if isinstance(v, list) else []
    except json.JSONDecodeError:
        return []


def _sid(o):
    sc = o.get("scope")
    return sc.get("scope_id") if isinstance(sc, dict) else sc


@lru_cache(maxsize=None)
def source_dates() -> dict:
    """source_id -> date string it became known (only for dated, uniquely-identified records)."""
    d = {}
    for r in L.load_outcome_reports():
        d[r["report_id"]] = r["reported_on"]
    for r in L.load_secondary_reports():
        d[r["report_id"]] = r["reported_on"]
    for r in L.load_ad_limits():
        d[r["limit_id"]] = r["reported_on"]
    for r in L.load_video_segment_metrics():
        d[r["segment_report_id"]] = r["reported_on"]
    for r in L.load_delivery_report():
        d[r["delivery_id"]] = r["delivery_date"]
    for r in L.load_ab_tests():
        d[r["comparison_id"]] = max(d.get(r["comparison_id"], ""), r["reported_on"])
    return d


def _allocs(row):
    out = []
    for a in _j(row, "allocations_json"):
        if isinstance(a, dict):
            out.append((a.get("ad_variant_id"), _sid(a), a.get("allocation_usd")))
    return out


def _applied_constraints(trace):
    if not trace:
        return []
    asm = (trace.get("assembly") or [{}])[-1]
    if asm.get("source") != "model":
        return []
    return [c for c in asm.get("constraints") or [] if c.get("applied")]


# ----------------------------------------------------------------- checks
def check_schema(row, bundle):
    v = validate_output(row, bundle["ev"])
    if v["errors"]:
        return C("schema_validate", "fail", "; ".join(f"{e['code']}: {e['msg']}" for e in v["errors"][:4])), v
    if v["warnings"]:
        return C("schema_validate", "warn", "; ".join(f"{e['code']}: {e['msg']}" for e in v["warnings"][:3])), v
    return C("schema_validate", "pass", "validate_output: no errors or warnings"), v


def check_caps(row, bundle, trace):
    caps, req = bundle["caps"], bundle["ev"]["request"]
    budget = req["budget_usd"] or 0.0
    problems, total, per_scope = [], 0.0, {}
    for ad, sid, amt in _allocs(row):
        if not isinstance(amt, (int, float)) or amt < 0:
            problems.append(f"{ad}@{sid}: bad amount {amt!r}")
            continue
        total += amt
        per_scope[sid] = per_scope.get(sid, 0.0) + amt
        sc = caps["scopes"].get(sid)
        if sc is None:
            problems.append(f"{ad}@{sid}: scope not in case")
        elif not sc["eligible"]:
            problems.append(f"{ad}@{sid}: scope ineligible")
        cap = max_allocation(caps, ad, sid)
        if amt > cap + TOL:
            problems.append(f"{ad}@{sid}: ${amt} > cap ${cap}")
    for sid, amt in per_scope.items():
        m = (caps["scopes"].get(sid) or {}).get("max_spend_usd")
        if m is not None and amt > m + TOL:
            problems.append(f"{sid}: total ${amt} > scope max ${m}")
    for g in _applied_constraints(trace):
        if g["kind"] in ("shared_cap", "ad_cap", "scope_cap") and g.get("max_usd") is not None:
            s = sum(a for ad, sid, a in _allocs(row) if isinstance(a, (int, float)) and
                    (not g["ad_ids"] or ad in g["ad_ids"]) and (not g["scope_ids"] or sid in g["scope_ids"]))
            if s > g["max_usd"] + TOL:
                problems.append(f"constraint {g['kind']} {g['ad_ids']}{g['scope_ids']} ${s} > ${g['max_usd']}")
        if g["kind"] == "exclusion":
            for ad, sid, a in _allocs(row):
                if (not g["ad_ids"] or ad in g["ad_ids"]) and (not g["scope_ids"] or sid in g["scope_ids"]):
                    problems.append(f"{ad}@{sid} funded despite exclusion “{g['quote'][:60]}”")
    if total > budget + TOL:
        problems.append(f"total ${round(total, 2)} > budget ${budget}")
    try:
        un = float(row.get("unallocated_budget_usd"))
        if abs(budget - total - un) > TOL:
            problems.append(f"unallocated {un} != budget {budget} - allocated {round(total, 2)}")
    except (TypeError, ValueError):
        problems.append("unallocated not numeric")
    if problems:
        return C("caps_budget", "fail", "; ".join(problems[:5]))
    return C("caps_budget", "pass", f"{len(per_scope)} scope(s), ${round(total, 2)} of ${budget:g} allocated within caps")


def check_funded_secondary(row, bundle):
    rows = {(r["ad_variant_id"], r["scope_id"]): r for r in bundle["table"]}
    allocs = _allocs(row)
    if not allocs:
        return C("funded_secondary_confirmed", "na", "nothing funded")
    bad = []
    for ad, sid, amt in allocs:
        r = rows.get((ad, sid))
        if r is None:
            bad.append(f"{ad}@{sid}: no delivery evidence")
            continue
        p, s = r["primary"], r["secondary"]
        if p["status"] != "confirmed":
            bad.append(f"{ad}@{sid}: primary {p['status']}")
        if s["status"] != "confirmed":
            bad.append(f"{ad}@{sid}: secondary {s['status']}")
        elif s["meets_limit"] is not True:
            bad.append(f"{ad}@{sid}: secondary {s['value']}% misses {s['operator']}{s['limit']}")
    if bad:
        return C("funded_secondary_confirmed", "fail", "; ".join(bad))
    return C("funded_secondary_confirmed", "pass", f"{len(allocs)} funded placement(s) all confirmed and within the limit")


def _cited_ids(row):
    ids = [e.get("source_id") for e in _j(row, "evidence_refs_json")]
    ids += [c.get("source_id") for c in _j(row, "creative_recommendations_json") if c.get("source_id")]
    ids += [c.get("comparison_id") for c in _j(row, "comparisons_json") if c.get("comparison_id")]
    return [i for i in ids if i]


def check_cutoff(row, bundle):
    as_of = bundle["ev"]["as_of"]
    dates, visible, known = source_dates(), _visible_ids(bundle), L.known_source_ids()
    late, foreign, unknown = [], [], []
    ids = _cited_ids(row)
    for sid in ids:
        if sid not in known:
            unknown.append(sid)
            continue
        dt = dates.get(sid)
        if dt and dt > as_of:
            late.append(f"{sid} ({dt})")
        if sid not in visible and not sid.startswith("campaign_briefs/"):
            foreign.append(sid)
    if late or unknown:
        return C("cutoff_citations", "fail", "; ".join(filter(None, [
            f"dated after as_of {as_of}: {', '.join(late)}" if late else "",
            f"unknown ids: {', '.join(unknown)}" if unknown else ""])))
    if foreign:
        return C("cutoff_citations", "warn", f"cited records outside this case's evidence: {', '.join(foreign[:6])}")
    return C("cutoff_citations", "pass", f"{len(ids)} citation(s), all known, in-case and dated <= {as_of}")


def check_constraints(bundle, trace):
    applied = _applied_constraints(trace)
    if not applied:
        found = len(((trace or {}).get("plan") or {}).get("constraints_found") or [])
        return C("constraints_grounded", "na", f"no constraint applied ({found} reported)")
    ev = bundle["ev"]
    sources = [ev["request"]["question"], (ev["brief"] or {}).get("text") or ""] + \
              [l["reason"] for l in ev["ad_limits"] + ev["upcoming_ad_limits"]]
    bad = [c for c in applied if not planner.grounded(c.get("quote") or "", sources)]
    if bad:
        return C("constraints_grounded", "fail", "; ".join(f"ungrounded {c['kind']}: “{(c.get('quote') or '')[:80]}”" for c in bad))
    return C("constraints_grounded", "pass", "; ".join(f"{c['kind']} {c['ad_ids'] or ''}{c['scope_ids'] or ''}"
                                                      f"{' $' + format(c['max_usd'], 'g') if c.get('max_usd') is not None else ''}: "
                                                      f"“{c['quote'][:70]}”" for c in applied))


def check_trace(trace):
    if trace is None:
        return C("trace_status", "fail", "no trace file")
    st = trace.get("status")
    turns = len(trace.get("turns") or [])
    info = f"status {st}, {turns} model call(s), {trace.get('inspections', 0)} inspection(s)"
    if st == "ok":
        return C("trace_status", "pass", info)
    if st == "repaired":
        return C("trace_status", "warn", info + "; first plan failed validation, repaired once")
    return C("trace_status", "warn" if st == "fallback" else "fail",
             info + f"; fallback: {trace.get('fallback_reason')}")


def _key(allocs):
    return sorted((a, s, round(float(x), 2)) for a, s, x in allocs)


def check_reference(row, bundle, trace):
    ours = _key(_allocs(row))
    plain = _key([(a["ad_variant_id"], a["scope_id"], a["allocation_usd"]) for a in planner.greedy(bundle)])
    if ours == plain:
        return C("reference_diff", "pass", "same as reference allocation"), "same"
    applied = _applied_constraints(trace)
    groups = [{"ad_ids": c["ad_ids"], "scope_ids": c["scope_ids"], "max_usd": c["max_usd"]}
              for c in applied if c["kind"] in ("shared_cap", "ad_cap", "scope_cap")]
    excl = {(a, s) for c in applied if c["kind"] == "exclusion" for a in (c["ad_ids"] or [None]) for s in (c["scope_ids"] or [None])}
    constrained = _key([(a["ad_variant_id"], a["scope_id"], a["allocation_usd"]) for a in planner.greedy(bundle, groups, excl)])
    ours_set, ref_set = set(ours), set(plain)
    delta = f"ours-only {sorted(ours_set - ref_set)}; reference-only {sorted(ref_set - ours_set)}"
    if applied and ours == constrained:
        return C("reference_diff", "pass", f"differs from plain reference, explained by grounded constraints ({delta})"), "constraints"
    spent = sum(x for *_, x in ours)
    ref_spent = sum(x for *_, x in plain)
    why = "underspends vs reference" if spent < ref_spent - TOL else ("reallocates" if abs(spent - ref_spent) <= TOL else "spends more")
    return C("reference_diff", "warn", f"model choice ({why}: ${spent:g} vs ${ref_spent:g}); {delta}"), why


def _norm(s):
    return planner._norm(s)


def check_creative(row, bundle, trace):
    crs = _j(row, "creative_recommendations_json")
    if not crs:
        return C("creative_evidence", "na", "no creative recommendations")
    ev = bundle["ev"]
    ads = {a["ad_id"]: a for a in ev["ads"] + ev["campaign_ads"]}
    visible = _visible_ids(bundle)
    inspected = {c["arguments"].get("ad_id") for t in (trace or {}).get("turns") or []
                 for c in t.get("tool_calls") or [] if c["name"] == "inspect_creative" and isinstance(c.get("arguments"), dict)}
    bounds = {}
    dels = {d["delivery_id"]: d for d in ev["deliveries"]}
    for s in ev["video_segments"]:
        ad = dels[s["delivery_id"]]["ad_id"]
        lo, hi = bounds.get(ad, (10**9, 0))
        bounds[ad] = (min(lo, s["segment_start_ms"]), max(hi, s["segment_end_ms"]))
    fails, warns, oks = [], [], []
    for i, c in enumerate(crs):
        ad, ref, src = c.get("ad_variant_id"), (c.get("reference") or "").strip(), c.get("source_id")
        tag = f"#{i} {ad or 'new'} {c.get('element')!r}"
        src_ok = bool(src) and src in visible
        if src and not src_ok:
            fails.append(f"{tag}: source_id {src} not in this case's evidence at cutoff")
            continue
        if ad is None:
            (oks if src_ok or ref else warns).append(f"{tag}: new idea" + ("" if src_ok or ref else " with no source or reference"))
            continue
        a = ads.get(ad)
        if a is None:
            fails.append(f"{tag}: unknown ad")
            continue
        kind = media_kind(a)
        ts = TS.findall(ref)
        in_copy = len(_norm(ref)) >= 8 and (_norm(ref).strip('"\'') in _norm((a.get("ad_copy") or "") + " " + (a.get("cta") or "")))
        if ts:
            if kind != "video":
                fails.append(f"{tag}: timestamp reference on a {kind} ad")
            elif ad not in bounds:
                warns.append(f"{tag}: timestamp {ref} but no segment rows to verify")
            else:
                lo, hi = bounds[ad]
                out = [f"{m}:{s}" for m, s in ts if not (lo <= int(m) * 60000 + float(s) * 1000 <= hi + 1)]
                (fails if out else oks).append(f"{tag}: timestamps {'outside segment range ' + str(out) if out else 'within segment rows'}")
        elif in_copy:
            oks.append(f"{tag}: reference is a line of the ad copy")
        elif kind in ("image", "image_carousel"):
            if ad in inspected:
                oks.append(f"{tag}: image detail, ad inspected")
            else:
                fails.append(f"{tag}: image detail cited but inspect_creative was not called on {ad}")
        elif src_ok:
            oks.append(f"{tag}: backed by {src}")
        elif ref:
            warns.append(f"{tag}: reference “{ref[:50]}” not found in copy and no source_id")
        else:
            fails.append(f"{tag}: no source_id and no reference")
    if fails:
        return C("creative_evidence", "fail", "; ".join(fails + warns))
    if warns:
        return C("creative_evidence", "warn", "; ".join(warns))
    return C("creative_evidence", "pass", "; ".join(oks))


def _close(a, b, tol=0.0051):
    if a is None or b is None:
        return a is b
    return abs(float(a) - float(b)) <= tol


def check_comparisons(row, bundle):
    out = {c.get("comparison_id"): c for c in _j(row, "comparisons_json") if c.get("status") == "analyzed"}
    eng = {c["comparison_id"]: c for c in bundle["arms"]}
    if not eng and not out:
        return C("comparison_metrics", "na", "no completed comparison visible at cutoff"), C("comparison_no_overclaim", "na", "")
    fails = []
    for cid in eng:
        if cid not in out:
            fails.append(f"{cid} visible at cutoff but not analyzed")
    for cid, c in out.items():
        e = eng.get(cid)
        if e is None:
            fails.append(f"{cid} analyzed but not visible at cutoff")
            continue
        got = {a.get("arm_id"): a for a in c.get("arm_results") or []}
        nums = {float(x) for x in NUM.findall((c.get("finding") or "").replace(",", ""))}
        for arm in e["arms"]:
            g = got.get(arm["arm_id"])
            if g is None:
                # no structured arm results: the finding text must state this arm's engine values
                need = [v for v in (arm["primary"]["value"], arm["secondary"]["value"]) if v is not None]
                miss = [v for v in need if not any(abs(v - n) <= 0.0051 for n in nums)]
                if miss:
                    fails.append(f"{cid}/{arm['arm_id']}: engine values {miss} not stated in the finding")
                continue
            p, s = arm["primary"], arm["secondary"]
            pairs = [("spend", g.get("spend_usd"), p["spend_usd"]), ("outcomes", g.get("qualifying_outcomes"), p["qualifying_outcomes"]),
                     ("primary", (g.get("primary") or {}).get("value"), p["value"]),
                     ("secondary", (g.get("secondary") or {}).get("value"), s["value"])]
            for name, x, y in pairs:
                if not _close(x, y):
                    fails.append(f"{cid}/{arm['arm_id']} {name} {x} != engine {y}")
            if (g.get("secondary") or {}).get("meets_limit") is not s["meets_limit"]:
                fails.append(f"{cid}/{arm['arm_id']} meets_limit mismatch")
    metric = C("comparison_metrics", "fail" if fails else "pass",
               "; ".join(fails) if fails else f"{len(out)} analyzed comparison(s) match ab_arm_metrics")
    # over-crediting: recompute isolation from the raw A/B rows, not from the output flag
    issues, ix = [], L.idx()
    text = " ".join([row.get("rationale") or ""] + [str(c.get("reason") or "") + " " + str(c.get("proposed_change") or "")
                                                    for c in _j(row, "creative_recommendations_json")])
    for cid, c in out.items():
        e = eng.get(cid)
        if e is None:
            continue
        rows = [r for a in next(x for x in bundle["ev"]["ab_tests"] if x["comparison_id"] == cid)["arms"] for r in a["rows"]]
        arm_ads = [ix["ad"].get(a["ad_ids"][0]) if a["ad_ids"] else None for a in e["arms"]]
        if abtext.isolates(abtext.varied(rows, arm_ads)):
            continue
        if not CAVEAT.search(c.get("finding") or ""):
            issues.append(f"{cid}: finding does not warn that the test did not isolate one element")
        for sent in re.split(r"(?<=[.!?])\s+", text):
            if CAUSAL.search(sent) and re.search(rf"{cid}|\btest\b|\bA/B\b|\barm", sent, re.I):
                issues.append(f"{cid} is not isolated but text credits a cause: “{sent[:100]}”")
    over = C("comparison_no_overclaim", "warn" if issues else "pass",
             "; ".join(issues) if issues else "no single-element credit from a non-isolating test")
    return metric, over


def _d(s):
    try:
        return date.fromisoformat(s)
    except (TypeError, ValueError):
        return None


def check_tests(row, bundle):
    ev = bundle["ev"]
    q = ev["request"]["question"]
    reasons = " ".join(l["reason"] for l in ev["ad_limits"] + ev["upcoming_ad_limits"])
    props = [c for c in _j(row, "comparisons_json") if c.get("status") == "proposed"]
    asks_test = bool(TEST_ASK.search(q))
    priced = bool(PRICE_WORDS.search(q + " " + reasons))
    dated = bool(DEADLINE_WORDS.search(q + " " + reasons))
    try:
        un = float(row.get("unallocated_budget_usd"))
    except (TypeError, ValueError):
        un = None
    fails, warns = [], []
    if asks_test and not props:
        warns.append("request asks for a test but none is proposed")
    for i, c in enumerate(props):
        tag = f"proposed #{i}"
        if not c.get("decision_rule"):
            fails.append(f"{tag}: no decision_rule")
        if not c.get("varied") or not c.get("held_fixed"):
            fails.append(f"{tag}: varied/held_fixed empty")
        est = c.get("estimated_cost_usd")
        if est is not None:
            per, n, fees = c.get("per_arm_media_usd"), c.get("n_arms"), c.get("fixed_fees_usd") or 0
            if per is not None and n and not _close(per * n + fees, est, TOL):
                fails.append(f"{tag}: estimated_cost {est} != {per}x{n}+{fees}")
            av = c.get("available_for_test_usd")
            if un is not None and not _close(av, un, TOL):
                fails.append(f"{tag}: available_for_test {av} != unallocated {un}")
            if av is not None and c.get("fits_budget") is not (est <= av + 1e-9):
                fails.append(f"{tag}: fits_budget {c.get('fits_budget')} inconsistent with {est} vs {av}")
        elif priced:
            warns.append(f"{tag}: request gives test prices but no estimated_cost_usd")
        if "fits_deadline" in c:
            rd, need = _d(c.get("result_date")), _d(c.get("result_needed_by"))
            st = _d(c.get("start_date"))
            if st and isinstance(c.get("delivery_days"), int) and isinstance(c.get("review_days"), int) and rd and \
                    st + timedelta(days=c["delivery_days"] + c["review_days"]) != rd:
                fails.append(f"{tag}: result_date {rd} != start + delivery + review")
            if rd and need and c["fits_deadline"] is not (rd <= need):
                fails.append(f"{tag}: fits_deadline inconsistent ({rd} vs {need})")
        elif dated and asks_test:
            warns.append(f"{tag}: request gives a result date but fits_deadline is missing")
    if not props and not asks_test:
        return C("test_design", "na", "no test requested or proposed")
    if fails:
        return C("test_design", "fail", "; ".join(fails + warns))
    if warns:
        return C("test_design", "warn", "; ".join(warns))
    return C("test_design", "pass", f"{len(props)} proposed test(s) complete; cost/timing consistent where given")


CHECK_ORDER = ["row_present", "schema_validate", "caps_budget", "funded_secondary_confirmed", "cutoff_citations",
               "constraints_grounded", "trace_status", "reference_diff", "creative_evidence", "comparison_metrics",
               "comparison_no_overclaim", "test_design", "llm_judge"]


def run_checks(case_id, row, trace, bundle) -> dict:
    if row is None:
        return {"checks": [C("row_present", "fail", "case missing from output.csv"), check_trace(trace)],
                "reference_reason": None, "validation": None}
    schema, val = check_schema(row, bundle)
    ref, why = check_reference(row, bundle, trace)
    cmp_m, cmp_o = check_comparisons(row, bundle)
    checks = [C("row_present", "pass", "row found"), schema, check_caps(row, bundle, trace),
              check_funded_secondary(row, bundle), check_cutoff(row, bundle), check_constraints(bundle, trace),
              check_trace(trace), ref, check_creative(row, bundle, trace), cmp_m, cmp_o, check_tests(row, bundle)]
    return {"checks": checks, "reference_reason": why, "validation": val}
