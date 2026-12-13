"""Deterministic evidence engine (pure Python, sqlite3, no LLM).

Public API:
    evidence(case_id)          -> all records visible at the request's as_of cutoff
    metrics_table(ev)          -> pooled primary/secondary metrics per (ad, scope)
    ab_arm_metrics(ev)         -> pooled metrics per A/B arm
    case_caps(case_id)         -> eligibility, scope caps and ad limits in force
    validate_output(row)       -> schema, budget, eligibility and cap checks for an output row
"""
from .caps import case_caps, max_allocation
from .evidence import evidence
from .metrics import (ab_arm_metrics, max_numerator_within_limit, meets, metrics_table,
                      primary_metric, public, secondary_metric)
from .validate import HEADER, validate_output

__all__ = ["evidence", "metrics_table", "ab_arm_metrics", "primary_metric", "secondary_metric",
           "case_caps", "max_allocation", "validate_output", "meets", "max_numerator_within_limit",
           "public", "HEADER"]
