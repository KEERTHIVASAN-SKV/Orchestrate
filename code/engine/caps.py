"""Per-case spend caps.

* Scope level: only ``eligible = 1`` scopes of the case can be funded. The scope's
  ``max_spend_usd`` caps the *sum* of allocations in that scope (NULL = no scope cap).
* Ad level: the ad limit in force for (scope, ad) is the one with the latest
  ``effective_on`` among rows with ``reported_on <= as_of`` and ``effective_on <= as_of``.
  Its ``max_spend_usd`` caps that ad in that scope (0 means blocked).
  ``remaining_capacity`` is an outcome/fulfilment ceiling; it is converted to a spend
  ceiling with the observed pooled cost per outcome when one is confirmed.
* The request budget caps the total.
"""
from __future__ import annotations

from .evidence import evidence as get_evidence
from .metrics import group_deliveries, primary_metric, r2


def _in_force(limits: list[dict]) -> dict:
    best = {}
    for r in limits:
        k = (r["scope_id"], r["ad_id"])
        if k not in best or (r["effective_on"], r["reported_on"], r["limit_id"]) > \
                (best[k]["effective_on"], best[k]["reported_on"], best[k]["limit_id"]):
            best[k] = r
    return best


def case_caps(case_id: str, ev: dict | None = None) -> dict:
    ev = ev or get_evidence(case_id)
    req = ev["request"]
    budget = req["budget_usd"]
    scopes = {s["scope_id"]: {"scope_id": s["scope_id"], "eligible": bool(s["eligible"]),
                              "max_spend_usd": s["max_spend_usd"], "region": s["region"],
                              "audience": s["audience"], "channel": s["channel"]}
              for s in ev["scopes"]}
    forced = _in_force(ev["ad_limits"])
    groups = group_deliveries(ev)
    pairs = set(groups) | {(ad, sid) for (sid, ad) in forced}
    ad_scope = {}
    for ad, sid in sorted(pairs):
        sc = scopes.get(sid)
        lim = forced.get((sid, ad))
        caps = []
        if sc is None or not sc["eligible"]:
            caps.append(0.0)
        elif sc["max_spend_usd"] is not None:
            caps.append(sc["max_spend_usd"])
        cap_spend = None
        if lim is not None:
            caps.append(lim["max_spend_usd"])
            if lim["remaining_capacity"] is not None and (ad, sid) in groups:
                p = primary_metric(ev, groups[(ad, sid)])
                if p["status"] == "confirmed" and p["qualifying_outcomes"]:
                    cpo = p["spend_usd"] / p["qualifying_outcomes"]
                    cap_spend = r2(lim["remaining_capacity"] * cpo)
        if budget is not None:
            caps.append(budget)
        ad_scope[(ad, sid)] = {
            "ad_variant_id": ad, "scope_id": sid,
            "scope_eligible": bool(sc and sc["eligible"]),
            "scope_max_spend_usd": sc["max_spend_usd"] if sc else None,
            "limit_id": lim["limit_id"] if lim else None,
            "limit_max_spend_usd": lim["max_spend_usd"] if lim else None,
            "remaining_capacity": lim["remaining_capacity"] if lim else None,
            "capacity_spend_usd": cap_spend,
            "limit_reason": lim["reason"] if lim else None,
            "has_delivery_history": (ad, sid) in groups,
            "max_allocation_usd": min(caps) if caps else None,
        }
    upcoming = [{"limit_id": r["limit_id"], "scope_id": r["scope_id"], "ad_id": r["ad_id"],
                 "max_spend_usd": r["max_spend_usd"], "effective_on": r["effective_on"],
                 "after_deadline": bool(req.get("decision_deadline")) and r["effective_on"] > req["decision_deadline"]}
                for r in ev["upcoming_ad_limits"]]
    return {"case_id": case_id, "budget_usd": budget, "scopes": scopes,
            "ad_scope": ad_scope, "upcoming_limits": upcoming}


def max_allocation(caps: dict, ad: str, scope_id: str) -> float:
    """Upper bound for a single (ad, scope) allocation; 0 for ineligible scopes."""
    entry = caps["ad_scope"].get((ad, scope_id))
    if entry is not None:
        return entry["max_allocation_usd"]
    sc = caps["scopes"].get(scope_id)
    if not sc or not sc["eligible"]:
        return 0.0
    vals = [v for v in (sc["max_spend_usd"], caps["budget_usd"]) if v is not None]
    return min(vals) if vals else float("inf")
