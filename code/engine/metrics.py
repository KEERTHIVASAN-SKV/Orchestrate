"""Pooled primary / secondary calculators.

Conventions (checked against dataset/sample_output.csv):
* Group key is (ad_id, scope_id). Several deliveries of the same ad in the same
  scope (or several deliveries in one A/B arm) are pooled: sum spend / sum outcomes,
  sum numerators / sum denominators. Ratios of sums, never averages of ratios.
* Only the ``selected`` snapshot of an outcome-stage report whose event equals the
  request's ``success_event`` counts as a qualifying outcome. Funnel events never do.
* Secondary rate = numerator / denominator * 100 for the request's ``secondary_metric``.
* Values are rounded with Python ``round(x, 2)`` for output; pass/fail uses exact ratios.
* Status: ``pending`` if any pooled input is pending, ``unavailable`` if a report is
  missing or the denominator is zero, otherwise ``confirmed``.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from fractions import Fraction

PRIMARY_UNITS = {"cost_per_outcome": "USD", "net_value": "USD", "max_confirmed_outcomes": "count"}


def r2(x):
    """Round like the worked samples: Python ``round(float, 2)``.

    82/16 = 5.125 is published as 5.12 (binary float, round-half-even), so a
    Decimal half-up rule would disagree with the reference on exact ties.
    """
    if x is None:
        return None
    return round(float(x), 2)


def meets(value: Fraction | float | None, operator: str, limit: float | None):
    if value is None or limit is None:
        return None
    lim = Fraction(str(limit))
    if operator == "<=":
        return value <= lim
    if operator == ">=":
        return value >= lim
    if operator == "<":
        return value < lim
    if operator == ">":
        return value > lim
    raise ValueError(f"unknown operator {operator!r}")


def max_numerator_within_limit(denominator: int, operator: str, limit_pct: float) -> int | None:
    """Largest numerator that still satisfies ``num/den*100 <op> limit`` (<= style only)."""
    if not denominator or operator not in ("<=", "<"):
        return None
    lim = Fraction(str(limit_pct)) * denominator / 100
    n = int(lim)  # floor for non-negative
    if operator == "<" and n == lim:
        n -= 1
    return max(n, 0)


def _selected(reports, pred):
    return [r for r in reports if r.get("selected") and pred(r)]


def primary_metric(ev: dict, delivery_ids: list[str]) -> dict:
    req = ev["request"]
    objective = req["objective"]
    dels = {d["delivery_id"]: d for d in ev["deliveries"]}
    spend = sum(dels[d]["spend_usd"] for d in delivery_ids)
    reps, pending, missing, outcomes = [], [], [], 0
    for did in delivery_ids:
        rs = _selected(ev["outcome_reports"], lambda r: r["delivery_id"] == did and r["is_success_event"])
        if not rs:
            missing.append(did)
            continue
        r = rs[0]
        reps.append(r["report_id"])
        if r["pending"]:
            pending.append(r["report_id"])
        else:
            outcomes += r["count"]
    status, value, exact = "confirmed", None, None
    if pending:
        status = "pending"
    elif missing:
        status = "unavailable"
    elif objective == "cost_per_outcome":
        if outcomes == 0:
            status = "unavailable"
        else:
            exact = Fraction(str(spend)) / outcomes
    elif objective == "net_value":
        unit_val = (req.get("outcome_value_usd") or 0) - (req.get("incentive_cost_usd") or 0)
        exact = Fraction(str(unit_val)) * outcomes - Fraction(str(spend))
    elif objective == "max_confirmed_outcomes":
        exact = Fraction(outcomes)
    else:
        raise ValueError(f"unknown objective {objective!r}")
    if exact is not None:
        value = r2(exact)
        if objective == "max_confirmed_outcomes":
            value = int(exact)
    return {
        "name": objective, "value": value, "unit": PRIMARY_UNITS[objective], "status": status,
        "spend_usd": r2(spend), "qualifying_outcomes": None if (pending or missing) else outcomes,
        "report_ids": reps, "pending_report_ids": pending, "missing_delivery_ids": missing,
        "_exact": exact,
    }


def _window_complete(report: dict, delivery: dict) -> bool:
    d0 = date.fromisoformat(delivery["delivery_date"])
    d1 = date.fromisoformat(report["reported_on"])
    return (d1 - d0).days >= report["window_days"]


def secondary_metric(ev: dict, delivery_ids: list[str]) -> dict:
    req = ev["request"]
    dels = {d["delivery_id"]: d for d in ev["deliveries"]}
    reps, pending, missing, settles = [], [], [], []
    num = den = 0
    windows, partial = set(), []
    for did in delivery_ids:
        rs = _selected(ev["secondary_reports"], lambda r: r["delivery_id"] == did and r["is_secondary_metric"])
        if not rs:
            missing.append(did)
            continue
        r = rs[0]
        reps.append(r["report_id"])
        windows.add(r["window_days"])
        if r["pending"]:
            pending.append(r["report_id"])
            settles.append(r["settles_on"])
            continue
        num += r["numerator"]
        den += r["denominator"]
        if not _window_complete(r, dels[did]):
            partial.append(r["report_id"])
    status, value, exact = "confirmed", None, None
    if pending:
        status = "pending"
    elif missing or den == 0:
        status = "unavailable"
    else:
        exact = Fraction(num * 100, den)
        value = r2(exact)
        if partial:
            status = "partial_window"
    ok = meets(exact, req["secondary_operator"], req["secondary_limit_pct"]) if status in ("confirmed",) else None
    return {
        "name": req["secondary_metric"], "value": value, "unit": "percent", "status": status,
        "operator": req["secondary_operator"], "limit": req["secondary_limit_pct"], "meets_limit": ok,
        "numerator": None if (pending or missing) else num,
        "denominator": None if (pending or missing) else den,
        "window_days": sorted(windows), "report_ids": reps, "pending_report_ids": pending,
        "settles_on": max(settles) if settles else None,
        "settles_by_deadline": (max(settles) <= req["decision_deadline"]) if settles and req.get("decision_deadline") else None,
        "partial_window_report_ids": partial, "missing_delivery_ids": missing, "_exact": exact,
    }


def group_deliveries(ev: dict, role: str = "client", delivered_only: bool = True) -> dict:
    g = defaultdict(list)
    for d in ev["deliveries"]:
        if d["role"] == role and (d["delivered_by_cutoff"] or not delivered_only):
            g[(d["ad_id"], d["scope_id"])].append(d["delivery_id"])
    return {k: sorted(v) for k, v in g.items()}


def metrics_table(ev: dict, eligible_only: bool = True, role: str = "client") -> list[dict]:
    """One pooled row per (ad, scope) with primary and secondary metrics."""
    scopes = {s["scope_id"]: s for s in ev["scopes"] + ev["peer_scopes"]}
    rows = []
    for (ad, sid), dids in sorted(group_deliveries(ev, role).items()):
        sc = scopes[sid]
        if role == "client" and eligible_only and not sc.get("eligible"):
            continue
        p = primary_metric(ev, dids)
        s = secondary_metric(ev, dids)
        rows.append({"ad_variant_id": ad, "scope_id": sid, "delivery_ids": dids,
                     "eligible": sc.get("eligible"), "primary": p, "secondary": s})
    return rows


def ab_arm_metrics(ev: dict) -> list[dict]:
    """Pooled metrics for each arm of each A/B comparison visible at the cutoff."""
    out = []
    for cmp_ in ev["ab_tests"]:
        arms = []
        for arm in cmp_["arms"]:
            dids = arm["delivery_ids"]
            ads = sorted({d["ad_id"] for d in ev["deliveries"] if d["delivery_id"] in dids})
            scopes = sorted({d["scope_id"] for d in ev["deliveries"] if d["delivery_id"] in dids})
            arms.append({"arm_id": arm["arm_id"], "delivery_ids": dids, "ad_ids": ads, "scope_ids": scopes,
                         "primary": primary_metric(ev, dids), "secondary": secondary_metric(ev, dids)})
        out.append({"comparison_id": cmp_["comparison_id"], "arms": arms})
    return out


def public(m: dict) -> dict:
    """Strip private keys (exact fractions) for JSON output."""
    return {k: v for k, v in m.items() if not k.startswith("_")}
