"""Evaluate an agent run: one verdict per case.

    python code/evaluation/main.py                        # ./output.csv + code/runs/traces/scored, judge = $LLM_MODEL
    python code/evaluation/main.py --sample               # sample run (code/runs/sample_output.generated.csv)
    python code/evaluation/main.py --no-judge             # deterministic checks only
    python code/evaluation/main.py --judge-model anthropic:<id> --workers 12

Writes code/evaluation/evaluation.md and code/runs/eval_results.csv. Judge calls go through
code/llm/client.py (cached, step="eval") under their own run_id, so they never mix with the
agent run in usage_report.md.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[1]
REPO_DIR = CODE_DIR.parent
sys.path.insert(0, str(CODE_DIR))

from engine import loaders as L  # noqa: E402
from llm import LLMClient  # noqa: E402

from agent.pack import build  # noqa: E402
from agent.planner import greedy  # noqa: E402
from evaluation import judge as J  # noqa: E402
from evaluation.checks import CHECK_ORDER, C, run_checks  # noqa: E402

SEVERITY = {"fail": 3, "warn": 1, "pass": 0, "na": 0}


def read_csv(path: Path) -> list[dict]:
    with open(path, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def load_trace(d: Path, cid: str):
    p = d / f"{cid}.json"
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"status": "corrupt", "turns": []}


def verdict_of(checks) -> tuple[str, int]:
    score = sum(SEVERITY[c["status"]] for c in checks)
    if any(c["status"] == "fail" for c in checks):
        return "FAIL", score
    if any(c["status"] == "warn" for c in checks):
        return "WARN", score
    return "PASS", score


def _steps(cid, res, trace, bundle, row) -> list[str]:
    ev = bundle["ev"]
    t = trace or {}
    pend = len(ev["pending_reports"])
    hidden = sum(ev["hidden_after_cutoff"].values())
    elig = sum(1 for r in bundle["table"] if r["eligible"])
    steps = [f"Retrieval: {len(ev['scopes'])} scopes ({sum(s['eligible'] for s in ev['scopes'])} eligible), "
             f"{elig} eligible ad×scope rows, {pend} pending report(s), {len(ev['ab_tests'])} completed comparison(s), "
             f"{hidden} record(s) hidden after as_of {ev['as_of']}."]
    if trace:
        tools = [c["name"] + (f"({c['arguments'].get('ad_id')})" if isinstance(c.get("arguments"), dict) else "")
                 for x in t.get("turns") or [] for c in x.get("tool_calls") or []]
        steps.append(f"Agent: status {t.get('status')}, {len(t.get('turns') or [])} call(s): {', '.join(tools) or 'none'}.")
    if row is not None:
        allocs = json.loads(row["allocations_json"] or "[]")
        steps.append("Decision: " + (", ".join(f"{a['ad_variant_id']}@{a['scope']['scope_id']} ${a['allocation_usd']}" for a in allocs)
                                     or "nothing funded") + f"; unallocated ${row['unallocated_budget_usd']}; reference "
                     f"{', '.join(f'{a['ad_variant_id']}@{a['scope_id']} ${a['allocation_usd']:g}' for a in greedy(bundle)) or 'nothing'}.")
    return steps


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Evaluate agent output and traces.")
    ap.add_argument("--sample", action="store_true")
    ap.add_argument("--output", type=Path, help="agent output CSV")
    ap.add_argument("--requests", type=Path, help="requests CSV defining the case list")
    ap.add_argument("--traces", type=Path, help="trace directory")
    ap.add_argument("--report", type=Path, default=CODE_DIR / "evaluation" / "evaluation.md")
    ap.add_argument("--results", type=Path, default=CODE_DIR / "runs" / "eval_results.csv")
    ap.add_argument("--judge-model", default=os.environ.get("EVAL_JUDGE_MODEL") or os.environ.get("LLM_MODEL"))
    ap.add_argument("--no-judge", action="store_true")
    ap.add_argument("--workers", type=int, default=int(os.environ.get("AGENT_WORKERS", 12)))
    ap.add_argument("--run-id", default=None, help="judge run id (default eval-<timestamp>)")
    a = ap.parse_args(argv)

    split = "sample" if a.sample else "scored"
    req_path = a.requests or (L.DATASET_DIR / ("sample_marketing_requests.csv" if a.sample else "marketing_requests.csv"))
    out_path = a.output or (CODE_DIR / "runs" / "sample_output.generated.csv" if a.sample else REPO_DIR / "output.csv")
    trace_dir = a.traces or (CODE_DIR / "runs" / "traces" / split)
    cases = [r["case_id"] for r in read_csv(req_path)]
    rows = {r["case_id"]: r for r in read_csv(out_path)} if out_path.is_file() else {}
    print(f"evaluating {len(cases)} {split} cases: output {out_path} ({len(rows)} rows), traces {trace_dir}")

    t0 = time.monotonic()
    per_case = {}
    for cid in cases:
        bundle = build(cid)
        trace = load_trace(trace_dir, cid)
        res = run_checks(cid, rows.get(cid), trace, bundle)
        per_case[cid] = {"res": res, "trace": trace, "bundle": bundle, "row": rows.get(cid)}
    print(f"deterministic checks done in {time.monotonic() - t0:.1f}s")

    judge_info = "skipped (--no-judge)" if a.no_judge else None
    if not a.no_judge and not a.judge_model:
        judge_info = "skipped (no judge model: set LLM_MODEL or --judge-model)"
    if not a.no_judge and a.judge_model and a.judge_model.split(":", 1)[0] == "offline":
        judge_info = "skipped (offline provider cannot judge)"
    verdicts = {}
    if judge_info is None:
        client = LLMClient(a.judge_model, run_id=a.run_id or "eval-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
        judge_info = f"{a.judge_model}, run_id {client.run_id}, batches of {J.BATCH}"
        payloads = [J.case_payload(cid, v["row"], v["trace"], v["bundle"]) for cid, v in per_case.items() if v["row"] is not None]
        print(f"judging {len(payloads)} cases in {-(-len(payloads) // J.BATCH)} batches with {a.judge_model}")
        verdicts = J.run_judge(client, payloads, a.workers)
    for cid, v in per_case.items():
        jv = verdicts.get(cid)
        if jv is None:
            chk = C("llm_judge", "na", judge_info)
        else:
            chk = C("llm_judge", {"pass": "pass", "fail": "fail"}.get(jv["status"], "warn"), jv["reason"])
        v["res"]["checks"].append(chk)
        v["verdict"], v["score"] = verdict_of(v["res"]["checks"])

    # ------------------------------------------------------------ results csv
    a.results.parent.mkdir(parents=True, exist_ok=True)
    cols = ["case_id", "verdict", "score", "trace_status", "reference_diff", "failed_checks", "warned_checks"] + \
           [f"{c}_status" for c in CHECK_ORDER] + ["judge_reason", "details"]
    with open(a.results, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, lineterminator="\n")
        w.writeheader()
        for cid in cases:
            v = per_case[cid]
            ch = {c["check"]: c for c in v["res"]["checks"]}
            w.writerow({"case_id": cid, "verdict": v["verdict"], "score": v["score"],
                        "trace_status": (v["trace"] or {}).get("status", "missing"),
                        "reference_diff": v["res"]["reference_reason"],
                        "failed_checks": ";".join(c for c in CHECK_ORDER if ch.get(c, {}).get("status") == "fail"),
                        "warned_checks": ";".join(c for c in CHECK_ORDER if ch.get(c, {}).get("status") == "warn"),
                        **{f"{c}_status": ch.get(c, {}).get("status", "na") for c in CHECK_ORDER},
                        "judge_reason": ch.get("llm_judge", {}).get("detail", ""),
                        "details": json.dumps({c: ch[c]["detail"] for c in CHECK_ORDER if c in ch and ch[c]["status"] in ("fail", "warn")},
                                              ensure_ascii=False)})

    # -------------------------------------------------------------- report md
    tally = {c: Counter() for c in CHECK_ORDER}
    for v in per_case.values():
        for c in v["res"]["checks"]:
            tally[c["check"]][c["status"]] += 1
    vc = Counter(v["verdict"] for v in per_case.values())
    ts = Counter((v["trace"] or {}).get("status", "missing") for v in per_case.values())
    refc = Counter(v["res"]["reference_reason"] for v in per_case.values())
    agent_runs = sorted({(v["trace"] or {}).get("run_id") for v in per_case.values() if v["trace"]} - {None})
    agent_models = sorted({(v["trace"] or {}).get("model") for v in per_case.values() if v["trace"]} - {None})
    n = len(cases)
    L_ = ["# Evaluation report", "",
          f"- Generated: {datetime.now(timezone.utc).isoformat(timespec='seconds')}",
          f"- Cases: {n} ({split}) from `{req_path.name}`; output `{out_path.name}` has {len(rows)} rows",
          f"- Agent run(s): {', '.join(agent_runs) or 'none (no traces)'}; agent model(s): {', '.join(agent_models) or 'n/a'}",
          f"- LLM judge: {judge_info}",
          f"- Verdicts: PASS {vc['PASS']}, WARN {vc['WARN']}, FAIL {vc['FAIL']}",
          f"- Trace status: " + ", ".join(f"{k} {v}" for k, v in sorted(ts.items())),
          f"- Final plan vs reference allocation: " + ", ".join(f"{k} {v}" for k, v in sorted(refc.items(), key=str)),
          "", "A case FAILs if any check fails, WARNs if any check warns, else PASSes. Score = 3 × fails + warns.", "",
          "## Pass rates by check", "",
          "| Check | Pass | Warn | Fail | N/A | Pass rate (of applicable) |", "|---|---:|---:|---:|---:|---:|"]
    for c in CHECK_ORDER:
        t = tally[c]
        app = t["pass"] + t["warn"] + t["fail"]
        rate = f"{100 * t['pass'] / app:.1f}%" if app else "n/a"
        L_.append(f"| {c} | {t['pass']} | {t['warn']} | {t['fail']} | {t['na']} | {rate} |")
    L_ += ["", "## Worst 10 cases", ""]
    worst = sorted(per_case.items(), key=lambda kv: (-kv[1]["score"], kv[0]))[:10]
    for cid, v in worst:
        bad = [c for c in v["res"]["checks"] if c["status"] in ("fail", "warn")]
        L_.append(f"- **{cid}** {v['verdict']} (score {v['score']}): " +
                  ("; ".join(f"{c['check']} {c['status']}: {c['detail'][:160]}" for c in bad) or "no issues"))
    L_ += ["", "## Checks", "",
           "- row_present / schema_validate: row exists; `engine.validate_output` (schema, budget reconciliation, eligibility, caps, metric recomputation).",
           "- caps_budget: allocations re-checked against scope eligibility, scope totals, ad limits in force, applied request constraints and the budget; unallocated = budget − allocations.",
           "- funded_secondary_confirmed: every funded ad×scope has a confirmed primary and a confirmed secondary that meets the limit.",
           "- cutoff_citations: every cited source_id exists, belongs to the case's evidence and is dated on or before as_of.",
           "- constraints_grounded: every constraint applied from the model's constraints_found quotes the request, brief or a limit reason verbatim.",
           "- trace_status: ok passes; repaired or fallback warns; missing trace fails.",
           "- reference_diff: final allocation vs the deterministic reference (greedy over qualifying rows); differences explained by grounded constraints pass, other differences warn with the reason.",
           "- creative_evidence: each creative recommendation cites a visible source_id, a timestamp inside the ad's segment rows, or an exact copy line; image-detail claims require an inspect_creative call on that ad.",
           "- comparison_metrics: each analyzed comparison's arm results equal `ab_arm_metrics`; every visible comparison is analyzed.",
           "- comparison_no_overclaim: when a test did not isolate one element, the finding says so and no text credits a single cause (heuristic, warn only).",
           "- test_design: proposed tests have arms, varied, held_fixed and a decision rule; cost and date fields are internally consistent and present when the request gives prices or a result date.",
           "- llm_judge: claim-vs-evidence consistency of the rationale and creative recommendations (batches of 5).",
           "", "## Per-case verdicts", ""]
    for cid in cases:
        v = per_case[cid]
        bad = [c for c in v["res"]["checks"] if c["status"] in ("fail", "warn")]
        reason = "; ".join(f"{c['check']}: {c['detail'][:200]}" for c in bad) or "all checks passed"
        jd = next((c for c in v["res"]["checks"] if c["check"] == "llm_judge"), None)
        L_.append(f"### {cid}: {v['verdict']}")
        L_.append(f"- Reason: {reason}")
        for s in _steps(cid, v["res"], v["trace"], v["bundle"], v["row"]):
            L_.append(f"- {s}")
        if jd and jd["status"] != "na":
            L_.append(f"- Judge: {jd['status']}: {jd['detail']}")
        L_.append("")
    a.report.parent.mkdir(parents=True, exist_ok=True)
    a.report.write_text("\n".join(L_), encoding="utf-8", newline="\n")

    print(f"\nverdicts: {dict(vc)}  trace status: {dict(ts)}")
    print("pass rates (pass / applicable):")
    for c in CHECK_ORDER:
        t = tally[c]
        app = t["pass"] + t["warn"] + t["fail"]
        print(f"  {c:<28} {t['pass']:>4}/{app:<4} warn {t['warn']:>3} fail {t['fail']:>3} na {t['na']:>3}")
    print("worst 10:")
    for cid, v in worst:
        print(f"  {cid:<9} {v['verdict']} score {v['score']}")
    print(f"\nwrote {a.report} and {a.results}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
