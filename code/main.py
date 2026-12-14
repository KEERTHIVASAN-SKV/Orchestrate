"""Campaign planning agent: one plan per request -> output.csv.

    python code/main.py                       # dataset/marketing_requests.csv -> ./output.csv
    python code/main.py --sample              # sample requests -> code/runs/sample_output.generated.csv + diff
    python code/main.py --model anthropic:<id> --workers 12
    python code/main.py --model offline:reference --sample   # dry run, no API key, no LLM

Re-running is resumable: every model call is cached on disk (code/.cache/llm), so finished
cases replay from cache and only missing calls hit the API. Each case writes a trace to
code/runs/traces/<split>/<case_id>.json; every model call is logged to code/runs/usage_ledger.jsonl.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent
REPO_DIR = CODE_DIR.parent
sys.path.insert(0, str(CODE_DIR))

from engine import HEADER  # noqa: E402
from engine import loaders as L  # noqa: E402
from llm import LLMClient  # noqa: E402

from agent import offline  # noqa: E402
from agent.runner import run_case  # noqa: E402

offline.register()


def read_cases(path: Path) -> list[str]:
    with open(path, encoding="utf-8", newline="") as fh:
        return [r["case_id"] for r in csv.DictReader(fh)]


def write_csv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=HEADER, lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
        w.writeheader()
        for r in rows:
            w.writerow({k: r[k] for k in HEADER})
    os.replace(tmp, path)


def _allocs(row):
    return sorted((a["ad_variant_id"], a["scope"]["scope_id"], float(a["allocation_usd"]))
                  for a in json.loads(row["allocations_json"]))


def _elements(row):
    return sorted((c.get("ad_variant_id") or "new", (c.get("element") or "").lower())
                  for c in json.loads(row["creative_recommendations_json"]))


def diff_against_sample(rows: list[dict]) -> int:
    with open(L.DATASET_DIR / "sample_output.csv", encoding="utf-8", newline="") as fh:
        ref = {r["case_id"]: r for r in csv.DictReader(fh)}
    same_alloc = same_un = same_cr_ad = 0
    print("\n=== per-case diff vs dataset/sample_output.csv (allocations | unallocated | creative element) ===")
    for r in rows:
        s = ref.get(r["case_id"])
        if s is None:
            print(f"{r['case_id']}: no worked plan")
            continue
        a_ok = _allocs(r) == _allocs(s)
        u_ok = abs(float(r["unallocated_budget_usd"]) - float(s["unallocated_budget_usd"])) < 0.005
        ge, se = _elements(r), _elements(s)
        c_ok = [x[0] for x in ge] == [x[0] for x in se]
        same_alloc += a_ok
        same_un += u_ok
        same_cr_ad += c_ok
        flag = "OK  " if a_ok and u_ok and c_ok else "DIFF"
        print(f"{flag} {r['case_id']}: alloc {'=' if a_ok else '≠'} | unalloc {r['unallocated_budget_usd']} vs "
              f"{s['unallocated_budget_usd']} | creative {ge or '[]'} vs {se or '[]'}")
        if not a_ok:
            print(f"       ours   {_allocs(r)}\n       sample {_allocs(s)}")
    n = len(rows)
    print(f"\nallocations identical {same_alloc}/{n}; unallocated identical {same_un}/{n}; "
          f"creative recs on the same ads {same_cr_ad}/{n} (element wording compared by eye above)")
    return same_alloc


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Generate campaign plans.")
    ap.add_argument("--sample", action="store_true", help="run the 37 sample requests and diff against sample_output.csv")
    ap.add_argument("--input", type=Path, help="requests CSV (default: dataset/marketing_requests.csv)")
    ap.add_argument("--output", type=Path, help="output CSV (default: ./output.csv, or code/runs/sample_output.generated.csv)")
    ap.add_argument("--model", default=os.environ.get("LLM_MODEL"), help="<provider>:<model-id> (default: $LLM_MODEL)")
    ap.add_argument("--workers", type=int, default=int(os.environ.get("AGENT_WORKERS", 12)))
    ap.add_argument("--cases", nargs="*", help="only these case_ids")
    ap.add_argument("--limit", type=int, help="only the first N cases")
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--traces-dir", type=Path, help="default: code/runs/traces/<split>")
    a = ap.parse_args(argv)
    if not a.model:
        ap.error("no model: pass --model <provider>:<model-id> or set LLM_MODEL (see code/.env.example)")

    split = "sample" if a.sample else "scored"
    inp = a.input or (L.DATASET_DIR / ("sample_marketing_requests.csv" if a.sample else "marketing_requests.csv"))
    out = a.output or (CODE_DIR / "runs" / "sample_output.generated.csv" if a.sample else REPO_DIR / "output.csv")
    traces = a.traces_dir or (CODE_DIR / "runs" / "traces" / split)
    traces.mkdir(parents=True, exist_ok=True)
    cases = read_cases(inp)
    if a.cases:
        cases = [c for c in cases if c in set(a.cases)]
    if a.limit:
        cases = cases[: a.limit]

    client = LLMClient(a.model, run_id=a.run_id)
    print(f"run {client.run_id}: {len(cases)} {split} cases, model {a.model}, workers {a.workers}, "
          f"cache {client.cache_mode} at {client.cache_dir}")
    results, lock, t0 = {}, threading.Lock(), time.monotonic()
    stats = {"ok": 0, "repaired": 0, "fallback": 0, "invalid": 0}

    def work(cid):
        row, trace = run_case(cid, client)
        (traces / f"{cid}.json").write_text(json.dumps(trace, ensure_ascii=False, indent=1, default=str),
                                            encoding="utf-8", newline="\n")
        return cid, row, trace

    with ThreadPoolExecutor(max_workers=max(1, a.workers)) as pool:
        futs = [pool.submit(work, c) for c in cases]
        for i, f in enumerate(as_completed(futs), 1):
            cid, row, trace = f.result()
            with lock:
                results[cid] = row
                stats[trace["status"]] = stats.get(trace["status"], 0) + 1
                if not trace["final_ok"]:
                    stats["invalid"] += 1
                calls = len(trace["turns"])
                hits = sum(t["cached"] for t in trace["turns"])
                tok = sum(sum(t["tokens"]) for t in trace["turns"])
                print(f"[{i:>3}/{len(cases)}] {cid:<9} {trace['status']:<8} calls={calls} cached={hits} "
                      f"tokens={tok:>6} insp={trace['inspections']} {trace['elapsed_s']:>5.1f}s "
                      f"elapsed={time.monotonic() - t0:6.1f}s"
                      + (f"  ({trace.get('fallback_reason')})" if trace["status"] == "fallback" else ""), flush=True)

    rows = [results[c] for c in cases]
    write_csv(out, rows)
    print(f"\nwrote {len(rows)} rows to {out}  status={stats}  run_id={client.run_id}")
    print(f"usage report: python -m evaluation.usage_report --run-id {client.run_id} --requests {len(rows)}  (from code/)")
    if a.sample:
        diff_against_sample(rows)
    return 0 if stats["invalid"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
