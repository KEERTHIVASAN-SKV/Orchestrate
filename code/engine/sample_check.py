"""Run the engine on the sample requests and compare with dataset/sample_output.csv.

Usage:  python -m engine.sample_check        (from the code/ directory)
Writes code/engine/reports/sample_check.md and prints a summary.
"""
from __future__ import annotations

import csv
import json
import sys
from collections import Counter
from pathlib import Path

from . import loaders as L
from .caps import case_caps, max_allocation
from .evidence import evidence
from .metrics import ab_arm_metrics, metrics_table
from .validate import validate_output

REPORT = Path(__file__).resolve().parent / "reports" / "sample_check.md"


def _sid(o):
    sc = o.get("scope")
    return sc.get("scope_id") if isinstance(sc, dict) else sc


def main() -> int:
    reqs = list(csv.DictReader(open(L.DATASET_DIR / "sample_marketing_requests.csv", encoding="utf-8", newline="")))
    outs = {r["case_id"]: r for r in csv.DictReader(open(L.DATASET_DIR / "sample_output.csv", encoding="utf-8", newline=""))}
    lines = ["# Engine vs sample_output.csv", ""]
    tally = Counter()
    issue_codes = Counter()
    detail = []
    for rq in reqs:
        cid = rq["case_id"]
        out = outs.get(cid)
        if out is None:
            detail.append(f"## {cid}\n- no worked plan in sample_output.csv\n")
            tally["missing_plan"] += 1
            continue
        ev = evidence(cid)
        caps = case_caps(cid, ev)
        table = {(r["ad_variant_id"], r["scope_id"]): r for r in metrics_table(ev, eligible_only=False)}
        dm = json.loads(out["decision_metrics_json"])
        sec = [f"## {cid} ({rq['objective']}, budget ${rq['budget_usd']}, as_of {rq['as_of']})"]
        case_mismatch = False
        for m in dm:
            key = (m["ad_variant_id"], _sid(m))
            tally["metric_rows"] += 1
            e = table.get(key)
            if e is None:
                sec.append(f"- {key}: not found in engine groups")
                tally["metric_row_unmatched"] += 1
                case_mismatch = True
                continue
            for part in ("primary", "secondary"):
                got, exp = m.get(part) or {}, e[part]
                fields = ["value", "status"] + (["meets_limit"] if part == "secondary" else [])
                for f in fields:
                    gv, xv = got.get(f), exp.get(f)
                    same = (gv == xv) if not (isinstance(gv, (int, float)) and isinstance(xv, (int, float))) \
                        else abs(gv - xv) <= 0.0051
                    tally[f"{part}.{f}.checked"] += 1
                    if not same:
                        tally[f"{part}.{f}.mismatch"] += 1
                        case_mismatch = True
                        sec.append(f"- {key} {part}.{f}: sample={gv!r} engine={xv!r} "
                                   f"(reports {exp['report_ids']}, pending {exp['pending_report_ids']})")
            for f, ef in (("spend_usd", e["primary"]["spend_usd"]), ("qualifying_outcomes", e["primary"]["qualifying_outcomes"])):
                if f in m:
                    tally[f"{f}.checked"] += 1
                    if not (m[f] == ef or (isinstance(m[f], (int, float)) and isinstance(ef, (int, float)) and abs(m[f] - ef) < 0.01)):
                        tally[f"{f}.mismatch"] += 1
                        case_mismatch = True
                        sec.append(f"- {key} {f}: sample={m[f]!r} engine={ef!r}")
        # coverage of decision metrics vs eligible engine groups
        listed = {(m["ad_variant_id"], _sid(m)) for m in dm}
        elig = {k for k, r in table.items() if r["eligible"]}
        not_listed = sorted(elig - listed)
        inel_listed = sorted(k for k in listed if k in table and not table[k]["eligible"])
        if not_listed:
            sec.append(f"- coverage: eligible engine groups not in sample decision_metrics: {not_listed}")
            tally["coverage.eligible_not_listed"] += len(not_listed)
        if inel_listed:
            sec.append(f"- coverage: sample lists ineligible groups: {inel_listed}")
            tally["coverage.ineligible_listed"] += len(inel_listed)
        # allocations vs caps
        allocs = json.loads(out["allocations_json"])
        budget = float(rq["budget_usd"])
        total = sum(a["allocation_usd"] for a in allocs)
        by_scope = Counter()
        for a in allocs:
            by_scope[_sid(a)] += a["allocation_usd"]
        for a in allocs:
            cap = max_allocation(caps, a["ad_variant_id"], _sid(a))
            tally["alloc.checked"] += 1
            if a["allocation_usd"] > cap + 0.011:
                tally["alloc.over_cap"] += 1
                case_mismatch = True
                sec.append(f"- allocation {a['ad_variant_id']}@{_sid(a)} ${a['allocation_usd']} > engine cap ${cap}")
            elif abs(a["allocation_usd"] - cap) <= 0.011:
                tally["alloc.at_cap"] += 1
            else:
                smax = caps["scopes"][_sid(a)]["max_spend_usd"]
                if abs(total - budget) <= 0.011:
                    why, k = "budget exhausted (remainder of budget)", "alloc.below_cap.budget_remainder"
                elif smax is not None and abs(by_scope[_sid(a)] - smax) <= 0.011:
                    why, k = f"scope cap ${smax} shared with another ad", "alloc.below_cap.shared_scope_cap"
                else:
                    why, k = "UNEXPLAINED", "alloc.below_cap.unexplained"
                tally[k] += 1
                sec.append(f"- note: allocation {a['ad_variant_id']}@{_sid(a)} ${a['allocation_usd']} "
                           f"below engine cap ${cap}: {why}")
        # analyzed comparisons: engine arm metrics for reference
        arms = {c["comparison_id"]: c for c in ab_arm_metrics(ev)}
        for c in json.loads(out["comparisons_json"]):
            if c.get("status") == "analyzed":
                eng = arms.get(c.get("comparison_id"))
                tally["comparisons.analyzed"] += 1
                if eng is None:
                    tally["comparisons.not_visible"] += 1
                    case_mismatch = True
                    sec.append(f"- comparison {c.get('comparison_id')} not visible to engine")
                    continue
                desc = "; ".join(
                    f"{a['arm_id']} {a['ad_ids']}@{a['scope_ids']} {a['primary']['name']}={a['primary']['value']} "
                    f"({a['primary']['status']}), {a['secondary']['name']}={a['secondary']['value']} "
                    f"({a['secondary']['status']}, meets={a['secondary']['meets_limit']})" for a in eng["arms"])
                sec.append(f"- comparison {c['comparison_id']} engine arms: {desc}")
                sec.append(f"  sample finding: {c.get('finding')}")
        # validator on the worked plan
        v = validate_output(out, ev)
        for x in v["errors"]:
            issue_codes["E:" + x["code"]] += 1
            sec.append(f"- validator ERROR {x['code']}: {x['msg']}")
            case_mismatch = True
        for x in v["warnings"]:
            issue_codes["W:" + x["code"]] += 1
            if not x["code"].startswith("metric."):  # metric diffs already listed above
                sec.append(f"- validator warning {x['code']}: {x['msg']}")
        tally["cases"] += 1
        tally["cases_with_mismatch"] += case_mismatch
        if len(sec) == 1:
            sec.append("- all checked metrics, allocations and validator checks match")
        detail.append("\n".join(sec) + "\n")
    lines.append("## Summary\n")
    for k in sorted(tally):
        lines.append(f"- {k}: {tally[k]}")
    lines.append("\n## Validator issue codes on worked plans\n")
    for k, n in issue_codes.most_common():
        lines.append(f"- {k}: {n}")
    lines.append("")
    lines += detail
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    print("\n".join(lines[: lines.index("") + 1 + len(tally) + len(issue_codes) + 6]))
    print(f"\nreport: {REPORT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
