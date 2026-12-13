"""Read-only loaders for the kickoff dataset (sqlite3 + csv, no third-party deps).

Every table is loaded once into a list of plain dicts and cached. Indexes that the
rest of the engine needs (by case, scope, delivery, ad) are built lazily.
"""
from __future__ import annotations

import csv
import os
import re
import sqlite3
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

csv.field_size_limit(10**9)

DATASET_DIR = Path(os.environ.get(
    "CAMPAIGN_DATASET_DIR",
    Path(__file__).resolve().parents[2] / "dataset",
))

# database file stem -> table name
TABLES = {
    "ab_tests": "ab_tests",
    "ad_limits": "ad_limits",
    "ads": "ads",
    "case_scopes": "case_scopes",
    "delivery_report": "delivery_report",
    "outcome_reports": "outcome_reports",
    "secondary_reports": "secondary_reports",
    "video_segment_metrics": "video_segment_metrics",
}

REQUEST_FILES = ("marketing_requests.csv", "sample_marketing_requests.csv")
NUMERIC_REQUEST_FIELDS = ("budget_usd", "outcome_value_usd", "incentive_cost_usd", "secondary_limit_pct")


def _read_table(stem: str) -> list[dict]:
    path = DATASET_DIR / f"{stem}.sqlite"
    # read-only URI so the kickoff inputs can never be modified
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(f'SELECT * FROM "{TABLES[stem]}"')]
    finally:
        con.close()


@lru_cache(maxsize=None)
def table(stem: str) -> tuple[dict, ...]:
    if stem not in TABLES:
        raise KeyError(f"unknown table {stem!r}")
    return tuple(_read_table(stem))


def load_ab_tests() -> tuple[dict, ...]: return table("ab_tests")
def load_ad_limits() -> tuple[dict, ...]: return table("ad_limits")
def load_ads() -> tuple[dict, ...]: return table("ads")
def load_case_scopes() -> tuple[dict, ...]: return table("case_scopes")
def load_delivery_report() -> tuple[dict, ...]: return table("delivery_report")
def load_outcome_reports() -> tuple[dict, ...]: return table("outcome_reports")
def load_secondary_reports() -> tuple[dict, ...]: return table("secondary_reports")
def load_video_segment_metrics() -> tuple[dict, ...]: return table("video_segment_metrics")


def _num(v: str):
    v = (v or "").strip()
    return float(v) if v else None


@lru_cache(maxsize=None)
def requests() -> dict[str, dict]:
    """All requests (scored + sample) keyed by case_id; numeric fields parsed."""
    out: dict[str, dict] = {}
    for name in REQUEST_FILES:
        path = DATASET_DIR / name
        if not path.exists():
            continue
        with open(path, encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                row = dict(row)
                for f in NUMERIC_REQUEST_FIELDS:
                    row[f] = _num(row.get(f))
                row["_source_file"] = name
                out[row["case_id"]] = row
    return out


def request(case_id: str) -> dict:
    try:
        return requests()[case_id]
    except KeyError:
        raise KeyError(f"unknown case_id {case_id!r}") from None


@lru_cache(maxsize=None)
def briefs() -> dict[str, dict]:
    """campaign_id -> {path, text} parsed from campaign_briefs/*.md."""
    out = {}
    for p in sorted((DATASET_DIR / "campaign_briefs").glob("*.md")):
        text = p.read_text(encoding="utf-8")
        m = re.search(r"Campaign ID\*\*\s*`(campaign_\d+)`", text)
        if m:
            out[m.group(1)] = {"path": f"campaign_briefs/{p.name}", "text": text}
    return out


def brief(campaign_id: str) -> dict | None:
    return briefs().get(campaign_id)


# ---------------------------------------------------------------- indexes
def _group(rows, key):
    g = defaultdict(list)
    for r in rows:
        g[r[key]].append(r)
    return dict(g)


@lru_cache(maxsize=None)
def idx() -> dict:
    scopes = load_case_scopes()
    deliveries = load_delivery_report()
    return {
        "scope": {s["scope_id"]: s for s in scopes},
        "scopes_by_case": _group([s for s in scopes if s["case_id"]], "case_id"),
        "ad": {a["ad_id"]: a for a in load_ads()},
        "ads_by_campaign": _group(load_ads(), "campaign_id"),
        "delivery": {d["delivery_id"]: d for d in deliveries},
        "deliveries_by_scope": _group(deliveries, "scope_id"),
        "deliveries_by_ad": _group(deliveries, "ad_id"),
        "outcomes_by_delivery": _group(load_outcome_reports(), "delivery_id"),
        "secondary_by_delivery": _group(load_secondary_reports(), "delivery_id"),
        "ab_by_delivery": _group(load_ab_tests(), "delivery_id"),
        "ab_by_comparison": _group(load_ab_tests(), "comparison_id"),
        "limits_by_scope": _group(load_ad_limits(), "scope_id"),
        "segments_by_delivery": _group(load_video_segment_metrics(), "delivery_id"),
    }


@lru_cache(maxsize=None)
def known_source_ids() -> frozenset:
    """Every ID a plan may legitimately cite in evidence_refs_json."""
    ids = set(requests())
    ids |= set(briefs())
    for stem, key in (("ab_tests", "comparison_id"), ("ab_tests", "arm_id"),
                      ("ad_limits", "limit_id"), ("ads", "ad_id"),
                      ("case_scopes", "scope_id"), ("delivery_report", "delivery_id"),
                      ("outcome_reports", "report_id"), ("secondary_reports", "report_id"),
                      ("video_segment_metrics", "segment_report_id")):
        ids |= {r[key] for r in table(stem)}
    ids |= {f"campaign_briefs/{Path(b['path']).name}" for b in briefs().values()}
    return frozenset(ids)
