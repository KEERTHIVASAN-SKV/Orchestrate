"""LLM judge: claim-vs-evidence consistency of the rationale and creative recommendations.

Cases are judged in batches of 5 with the same LLMClient as the agent (step="eval").
The judge sees the engine's evidence for each case, never the agent's chain of thought,
and returns pass/fail plus a one-line reason per case.
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

from agent.pack import media_kind

BATCH = 5

SYSTEM = """You audit marketing campaign plans. For each case you get the client's question, the \
plan's rationale and creative recommendations, and the evidence records computed from the database \
(metrics, statuses, limits, A/B results, video segment rows, ad copy).

Judge ONLY claim-vs-evidence consistency: every number, status, ad ID, scope, timestamp, quoted copy \
line or causal statement in the rationale and creative recommendations must be supported by the \
evidence shown. Do not judge strategy, completeness, tone or whether you would allocate differently.
- fail if any claim contradicts the evidence, cites a number not derivable from it, calls a pending \
or failing result passing (or the reverse), quotes copy that is not in the ad, gives a timestamp not \
covered by the segment rows, or credits one element for a result when the comparison changed more \
than one thing.
- Image-detail claims for an ad listed in inspected_ads cannot be checked here; do not fail on them alone.
- Rounding to the nearest cent or 0.01 point is fine. Simple arithmetic derived from the evidence is fine.
Call submit_verdicts once with one verdict per case_id. Each reason is one line (<= 25 words) naming \
the specific unsupported claim, or what was checked for a pass."""

TOOL = {
    "name": "submit_verdicts",
    "description": "Return one verdict per case.",
    "input_schema": {
        "type": "object",
        "properties": {"verdicts": {"type": "array", "items": {
            "type": "object",
            "properties": {"case_id": {"type": "string"}, "verdict": {"type": "string", "enum": ["pass", "fail"]},
                           "reason": {"type": "string"}},
            "required": ["case_id", "verdict", "reason"]}}},
        "required": ["verdicts"],
    },
}


def _j(row, col):
    try:
        return json.loads(row.get(col) or "[]")
    except json.JSONDecodeError:
        return []


def case_payload(case_id, row, trace, bundle) -> dict:
    ev = bundle["ev"]
    req = ev["request"]
    crs = _j(row, "creative_recommendations_json")
    cited_ads = {c.get("ad_variant_id") for c in crs if c.get("ad_variant_id")}
    allocs = _j(row, "allocations_json")
    funded = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in allocs}
    cited_ads |= {a for a, _ in funded}
    ads = {a["ad_id"]: a for a in ev["ads"] + ev["campaign_ads"]}
    dels = {d["delivery_id"]: d for d in ev["deliveries"]}
    inspected = sorted({c["arguments"].get("ad_id") for t in (trace or {}).get("turns") or []
                        for c in t.get("tool_calls") or [] if c["name"] == "inspect_creative" and isinstance(c.get("arguments"), dict)})
    metrics = []
    for r in bundle["table"]:
        if not r["eligible"]:
            continue
        p, s = r["primary"], r["secondary"]
        metrics.append({"ad": r["ad_variant_id"], "scope": r["scope_id"], "funded": (r["ad_variant_id"], r["scope_id"]) in funded,
                        "spend": p["spend_usd"], "outcomes": p["qualifying_outcomes"], "primary": [p["value"], p["status"]],
                        "secondary": [s["value"], s["status"], f"{s['numerator']}/{s['denominator']}", s["meets_limit"], s["settles_on"]]})
    return {
        "case_id": case_id,
        "question": req["question"],
        "request": {"budget_usd": req["budget_usd"], "objective": req["objective"], "success_event": req["success_event"],
                    "outcome_value_usd": req["outcome_value_usd"], "incentive_cost_usd": req["incentive_cost_usd"],
                    "secondary": f"{req['secondary_metric']} {req['secondary_operator']} {req['secondary_limit_pct']}",
                    "as_of": req["as_of"], "decision_deadline": req["decision_deadline"]},
        "scopes": [{"scope_id": s["scope_id"], "eligible": s["eligible"], "max_spend_usd": s["max_spend_usd"],
                    "region": s["region"], "audience": s["audience"], "channel": s["channel"], "language": s["language"]}
                   for s in ev["scopes"]],
        "metrics": metrics,
        "ineligible_rows": [{"ad": r["ad_variant_id"], "scope": r["scope_id"], "outcomes": r["primary"]["qualifying_outcomes"],
                             "secondary": r["secondary"]["value"]} for r in bundle["table"] if not r["eligible"]],
        "ad_limits": [{"id": l["limit_id"], "ad": l["ad_id"], "scope": l["scope_id"], "max_usd": l["max_spend_usd"],
                       "effective_on": l["effective_on"], "reason": l["reason"]} for l in ev["ad_limits"] + ev["upcoming_ad_limits"]],
        "ab_findings": [{"comparison_id": c["comparison_id"], "varied": c.get("varied"), "finding": c.get("finding")}
                        for c in _j(row, "comparisons_json") if c.get("status") == "analyzed"],
        "proposed_tests": [c for c in _j(row, "comparisons_json") if c.get("status") == "proposed"],
        "ads": [{"ad_id": a, "copy": ads[a]["ad_copy"], "cta": ads[a]["cta"], "media": media_kind(ads[a])}
                for a in sorted(cited_ads) if a in ads],
        "video_segments": [{"id": s["segment_report_id"], "ad": dels[s["delivery_id"]]["ad_id"], "delivery": s["delivery_id"],
                            "ms": [s["segment_start_ms"], s["segment_end_ms"]],
                            "playbacks": [s["playbacks_at_start"], s["playbacks_at_end"]], "cta_clicks": s["cta_clicks"]}
                           for s in ev["video_segments"] if dels[s["delivery_id"]]["ad_id"] in cited_ads],
        "inspected_ads": inspected,
        "plan": {"allocations": [(a["ad_variant_id"], a["scope"]["scope_id"], a["allocation_usd"]) for a in allocs],
                 "unallocated_usd": row.get("unallocated_budget_usd"),
                 "rationale": row.get("rationale"), "creative_recommendations": crs},
    }


def judge_batch(client, items: list[dict]) -> dict:
    ids = [x["case_id"] for x in items]
    msgs = [{"role": "system", "content": SYSTEM},
            {"role": "user", "content": "Cases (JSON):\n" + json.dumps(items, ensure_ascii=False, separators=(",", ":"))}]
    out = {}
    try:
        resp = client.complete(msgs, tools=[TOOL], case_id=",".join(ids), step="eval", max_tokens=2048)
        call = next((c for c in resp.tool_calls if c["name"] == "submit_verdicts"), None)
        verdicts = (call or {}).get("arguments", {}).get("verdicts") or []
        for v in verdicts:
            if v.get("case_id") in ids and v.get("verdict") in ("pass", "fail"):
                out[v["case_id"]] = {"status": v["verdict"], "reason": " ".join(str(v.get("reason") or "").split())[:300],
                                     "cached": resp.cached}
        for cid in ids:
            out.setdefault(cid, {"status": "error", "reason": "judge returned no verdict for this case", "cached": resp.cached})
    except Exception as exc:  # noqa: BLE001
        for cid in ids:
            out[cid] = {"status": "error", "reason": f"judge call failed: {type(exc).__name__}: {str(exc)[:150]}", "cached": False}
    return out


def run_judge(client, payloads: list[dict], workers: int = 12) -> dict:
    batches = [payloads[i:i + BATCH] for i in range(0, len(payloads), BATCH)]
    results = {}
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for i, res in enumerate(pool.map(lambda b: judge_batch(client, b), batches), 1):
            results.update(res)
            print(f"  judge batch {i}/{len(batches)}", flush=True)
    return results
