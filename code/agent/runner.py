"""Run the planning agent for one case and return (output_row, trace)."""
from __future__ import annotations

import json
import time
import traceback

from engine import loaders as L
from engine import validate_output

from . import assemble, planner, prompts
from .pack import build, media_paths, media_kind

MAX_INSPECTIONS = 3
MAX_IMAGES_PER_INSPECTION = 4


def _ads_by_id(ev):
    return {a["ad_id"]: a for a in ev["ads"] + ev["campaign_ads"]}


def inspect_creative(bundle: dict, args: dict) -> tuple[str, list[dict]]:
    """Return (tool_result_text, image_parts)."""
    ev = bundle["ev"]
    ad = _ads_by_id(ev).get(args.get("ad_id"))
    if ad is None:
        known = sorted(_ads_by_id(ev))
        return json.dumps({"error": f"unknown ad_id {args.get('ad_id')!r}", "known_ad_ids": known}), []
    info = {"ad_id": ad["ad_id"], "source": ad["ad_source"], "brand": ad["brand"], "copy": ad["ad_copy"],
            "cta": ad["cta"], "media": media_kind(ad)}
    paths = media_paths(ad)
    kind = media_kind(ad)
    images = []
    if kind == "video":
        segs = [s for s in bundle["pack"]["video_segments"] if s["ad_id"] == ad["ad_id"]]
        info["video_note"] = ("Video frames are not available to view. Use the segment rows: timestamps are measured "
                              "from the start of the original video; cta_clicks and playback drop-off per window.")
        info["segment_rows"] = segs or "no segment metrics recorded for this ad's deliveries at the cutoff"
    elif kind in ("image", "image_carousel"):
        idx = args.get("file_index")
        chosen = [paths[idx]] if isinstance(idx, int) and 0 <= idx < len(paths) else paths[:MAX_IMAGES_PER_INSPECTION]
        info["files"] = [f"{i}: {p.rsplit('/', 1)[-1]}" for i, p in enumerate(paths)]
        info["attached"] = [p.rsplit("/", 1)[-1] for p in chosen]
        for p in chosen:
            if (L.DATASET_DIR / p).is_file():
                images.append({"type": "image", "path": str(L.DATASET_DIR / p)})
        if len(images) < len(chosen):
            info["missing_files"] = len(chosen) - len(images)
    return json.dumps(info, ensure_ascii=False), images


def _pack_message(bundle: dict) -> str:
    pk = dict(bundle["pack"])
    pk["reference_allocation"] = bundle["reference"]
    pk["reference_unallocated_usd"] = planner.money((bundle["caps"]["budget_usd"] or 0) -
                                                    sum(a["allocation_usd"] for a in bundle["reference"]))
    return ("Evidence pack (JSON):\n" + json.dumps(pk, ensure_ascii=False, separators=(",", ":")) +
            "\n\nAnswer the request in `request.question`. Inspect creatives if needed, then call submit_plan.")


def _finalize(case_id: str, bundle: dict, plan: dict | None, trace: dict) -> tuple[dict, dict]:
    """Deterministic assembly from a model plan (or None for the fallback)."""
    budget = bundle["caps"]["budget_usd"] or 0.0
    if plan is None:
        groups, excl, clog = [], set(), []
        allocations = planner.greedy(bundle)
        clamp_notes = []
        crs, cr_notes, cmps_p, cmp_notes = [], [], [], []
        rationale = _fallback_rationale(bundle, allocations)
    else:
        groups, excl, clog = planner.apply_constraints(plan.get("constraints_found"), bundle)
        allocations, clamp_notes = planner.clamp_picks(plan.get("picks"), bundle, groups, excl)
        crs, cr_notes = assemble.creative_recommendations(plan.get("creative_recommendations"), bundle)
        rationale = plan.get("rationale") or ""
    unallocated = round(budget - sum(a["allocation_usd"] for a in allocations), 2)
    if plan is not None:
        cmps_p, cmp_notes = assemble.proposed_comparisons(plan.get("proposed_comparisons"), unallocated)
    cmps = assemble.analyzed_comparisons(bundle) + cmps_p
    dm = assemble.decision_metrics(bundle, allocations)
    refs = assemble.evidence_refs(bundle, allocations, crs, clog)
    row = assemble.row(case_id, allocations, unallocated, dm, crs, cmps, refs, rationale)
    reference = planner.greedy(bundle, groups, excl)
    trace.setdefault("assembly", []).append({
        "source": "fallback" if plan is None else "model",
        "constraints": clog, "clamp_notes": clamp_notes, "creative_notes": cr_notes, "comparison_notes": cmp_notes,
        "allocations": allocations, "unallocated_usd": unallocated,
        "reference_allocation_with_constraints": reference,
        "differs_from_reference": _key(allocations) != _key(reference),
    })
    return row, validate_output(row, bundle["ev"])


def _key(allocs):
    return sorted((a["ad_variant_id"], a["scope_id"], round(a["allocation_usd"], 2)) for a in allocs)


def _fallback_rationale(bundle, allocations) -> str:
    req = bundle["ev"]["request"]
    if not allocations:
        return (f"No placement has a confirmed primary result and a confirmed {req['secondary_metric']} within "
                f"{req['secondary_operator']} {req['secondary_limit_pct']:g}% with room under its caps, so the budget "
                "stays unallocated until pending or missing reports settle.")
    picks = ", ".join(f"{a['ad_variant_id']} in {a['scope_id']} (${planner.money(a['allocation_usd'])})" for a in allocations)
    return (f"Funded {picks}: these placements have confirmed results that meet the {req['secondary_metric']} "
            f"limit and rank best on {req['objective']}; each amount is capped by its scope and ad limits. "
            "Placements with pending or failing secondary results were not funded.")


def run_case(case_id: str, client) -> tuple[dict, dict]:
    t0 = time.monotonic()
    trace = {"case_id": case_id, "model": client.model, "run_id": client.run_id, "turns": [], "status": None}
    bundle = build(case_id)
    bundle["reference"] = planner.greedy(bundle)
    trace["evidence_summary"] = {
        "scopes": len(bundle["ev"]["scopes"]), "candidates": len(bundle["table"]),
        "ab_tests": [c["comparison_id"] for c in bundle["ev"]["ab_tests"]],
        "pending_reports": bundle["ev"]["pending_reports"], "hidden_after_cutoff": bundle["ev"]["hidden_after_cutoff"],
        "reference_allocation": bundle["reference"],
    }
    messages = [{"role": "system", "content": prompts.SYSTEM}, {"role": "user", "content": _pack_message(bundle)}]
    tools = [prompts.INSPECT_TOOL, prompts.SUBMIT_TOOL]
    inspections, plan, submit_id, repaired = 0, None, None, False
    row = result = None
    try:
        for turn in range(MAX_INSPECTIONS + 4):
            # tools stay constant across turns (stable history for providers); the limit is enforced below
            resp = client.complete(messages, tools=tools, case_id=case_id, step=f"turn{turn}")
            trace["turns"].append({"turn": turn, "cached": resp.cached, "stop": resp.stop_reason,
                                   "tokens": [resp.input_tokens, resp.output_tokens], "text": resp.text[:2000],
                                   "tool_calls": [{"name": c["name"], "arguments": c["arguments"] if c["name"] != "submit_plan" else "<plan>"}
                                                  for c in resp.tool_calls]})
            messages.append(resp.as_message())
            if not resp.tool_calls:
                messages.append({"role": "user", "content": prompts.NUDGE})
                continue
            images, submitted = [], None
            for call in resp.tool_calls:
                if call["name"] == "submit_plan":
                    submitted = call
                    continue
                if call["name"] == "inspect_creative" and inspections < MAX_INSPECTIONS:
                    inspections += 1
                    text, imgs = inspect_creative(bundle, call["arguments"] or {})
                    images += imgs
                else:
                    text = json.dumps({"error": "inspection limit reached; call submit_plan"})
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": text})
            if submitted is None:
                if images:
                    messages.append({"role": "user", "content": [{"type": "text", "text": "Requested creative files:"}] + images})
                continue
            plan, submit_id = submitted["arguments"] or {}, submitted["id"]
            trace["plan"] = plan
            row, result = _finalize(case_id, bundle, plan, trace)
            trace["validation"] = [result]
            if result["ok"] or repaired:
                break
            repaired = True
            messages.append({"role": "tool", "tool_call_id": submit_id, "content": prompts.repair_message(result["errors"])})
            plan = None
        if row is None or not result["ok"]:
            trace["status"] = "fallback"
            trace["fallback_reason"] = "no submit_plan" if row is None else "validation errors after repair"
            row, result = _finalize(case_id, bundle, None, trace)
            trace.setdefault("validation", []).append(result)
        else:
            trace["status"] = "repaired" if repaired else "ok"
    except Exception as exc:  # noqa: BLE001 - a case must never kill the batch
        trace["status"] = "fallback"
        trace["fallback_reason"] = f"{type(exc).__name__}: {exc}"
        trace["error"] = traceback.format_exc(limit=6)
        row, result = _finalize(case_id, bundle, None, trace)
        trace.setdefault("validation", []).append(result)
    trace["inspections"] = inspections
    trace["final_ok"] = result["ok"]
    trace["elapsed_s"] = round(time.monotonic() - t0, 2)
    return row, trace
