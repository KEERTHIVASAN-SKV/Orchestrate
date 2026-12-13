"""Aggregate the LLM usage ledger (jsonl) into evaluation/usage_report.md.

Usage (from code/):
    python -m evaluation.usage_report                      # latest run_id in the ledger
    python -m evaluation.usage_report --run-id <id> --requests 500
    python -m evaluation.usage_report --ledger runs/usage_ledger.jsonl --out evaluation/usage_report.md

Tokens are reported twice: all calls (including cache hits replayed from an earlier
run) and billed calls (cache misses). Cost uses billed tokens and llm/pricing.json.
Per-request averages divide by --requests, or by the number of distinct case_ids.
"""
from __future__ import annotations

import argparse
import json
from collections import defaultdict
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parents[1]


def read_ledger(path: Path) -> list[dict]:
    rows = []
    with open(path, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise SystemExit(f"{path}:{n}: invalid JSON ({exc})")
    return rows


def latest_run_id(rows: list[dict]) -> str | None:
    last = {}
    for r in rows:
        last[r.get("run_id")] = r.get("ts") or ""
    return max(last, key=lambda k: last[k]) if last else None


def aggregate(rows: list[dict], pricing: dict, n_requests: int | None = None) -> dict:
    per = defaultdict(lambda: {"calls": 0, "cached_calls": 0, "input_tokens": 0, "output_tokens": 0,
                               "billed_input_tokens": 0, "billed_output_tokens": 0})
    cases = set()
    for r in rows:
        key = f"{r['provider']}:{r['model']}"
        m = per[key]
        m["calls"] += 1
        m["input_tokens"] += r.get("input_tokens") or 0
        m["output_tokens"] += r.get("output_tokens") or 0
        if r.get("cached"):
            m["cached_calls"] += 1
        else:
            m["billed_input_tokens"] += r.get("input_tokens") or 0
            m["billed_output_tokens"] += r.get("output_tokens") or 0
        if r.get("case_id"):
            cases.add(r["case_id"])
    prices = pricing.get("models", {})
    total = {"calls": 0, "cached_calls": 0, "input_tokens": 0, "output_tokens": 0,
             "billed_input_tokens": 0, "billed_output_tokens": 0, "cost_usd": 0.0, "unpriced": []}
    for key, m in per.items():
        p = prices.get(key)
        if p:
            m["cost_usd"] = (m["billed_input_tokens"] * p["input_per_mtok"] +
                             m["billed_output_tokens"] * p["output_per_mtok"]) / 1e6
            total["cost_usd"] += m["cost_usd"]
        else:
            m["cost_usd"] = None
            total["unpriced"].append(key)
        for k in ("calls", "cached_calls", "input_tokens", "output_tokens", "billed_input_tokens", "billed_output_tokens"):
            total[k] += m[k]
    n = n_requests or len(cases)
    return {"models": dict(sorted(per.items())), "total": total, "requests": n, "distinct_cases": len(cases)}


def _fmt_cost(v):
    return "not priced" if v is None else f"${v:,.4f}"


def render(agg: dict, run_id: str | None, ledger: Path) -> str:
    t, n = agg["total"], agg["requests"] or 1
    tot_tokens = t["input_tokens"] + t["output_tokens"]
    billed = t["billed_input_tokens"] + t["billed_output_tokens"]
    cost = None if t["unpriced"] and not t["cost_usd"] else t["cost_usd"]
    lines = [
        "# Token usage and cost", "",
        f"- Run ID: `{run_id}`",
        f"- Ledger: `{ledger.name}` ({t['calls']} model calls)",
        f"- Requests in run: {agg['requests']} (distinct case_ids in ledger: {agg['distinct_cases']})",
        "", "## Per model", "",
        "| Provider | Model | Calls | Cache hits | Input tokens | Output tokens | Total tokens | Billed input | Billed output | Est. cost |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for key, m in agg["models"].items():
        prov, model = key.split(":", 1)
        lines.append(f"| {prov} | {model} | {m['calls']:,} | {m['cached_calls']:,} | {m['input_tokens']:,} | "
                     f"{m['output_tokens']:,} | {m['input_tokens'] + m['output_tokens']:,} | "
                     f"{m['billed_input_tokens']:,} | {m['billed_output_tokens']:,} | {_fmt_cost(m['cost_usd'])} |")
    lines += [
        f"| **All** | | **{t['calls']:,}** | **{t['cached_calls']:,}** | **{t['input_tokens']:,}** | "
        f"**{t['output_tokens']:,}** | **{tot_tokens:,}** | **{t['billed_input_tokens']:,}** | "
        f"**{t['billed_output_tokens']:,}** | **{_fmt_cost(cost)}** |",
        "", "## Totals", "",
        f"- Total tokens (all calls): {tot_tokens:,}",
        f"- Billed tokens (cache misses): {billed:,}",
        f"- Average tokens per request: {tot_tokens / n:,.1f} (billed {billed / n:,.1f})",
        f"- Model calls per request: {t['calls'] / n:,.2f}",
        f"- Estimated total cost: {_fmt_cost(cost)}",
        f"- Estimated cost per request: {_fmt_cost(None if cost is None else cost / n)}",
    ]
    if t["unpriced"]:
        lines.append(f"- Models without a price in llm/pricing.json (excluded from cost): {', '.join(sorted(t['unpriced']))}")
    lines += ["", "Cache hits replay a response stored by an earlier call and are not billed. "
              "Prices are USD per 1M tokens from `llm/pricing.json`.", ""]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--ledger", type=Path, default=CODE_DIR / "runs" / "usage_ledger.jsonl")
    ap.add_argument("--pricing", type=Path, default=CODE_DIR / "llm" / "pricing.json")
    ap.add_argument("--out", type=Path, default=CODE_DIR / "evaluation" / "usage_report.md")
    ap.add_argument("--run-id", default=None, help="defaults to the latest run in the ledger")
    ap.add_argument("--requests", type=int, default=None, help="number of requests in the run")
    a = ap.parse_args(argv)
    rows = read_ledger(a.ledger)
    run_id = a.run_id or latest_run_id(rows)
    rows = [r for r in rows if r.get("run_id") == run_id]
    if not rows:
        raise SystemExit(f"no ledger rows for run_id {run_id!r}")
    pricing = json.loads(a.pricing.read_text(encoding="utf-8")) if a.pricing.is_file() else {"models": {}}
    text = render(aggregate(rows, pricing, a.requests), run_id, a.ledger)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(text, encoding="utf-8", newline="\n")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
