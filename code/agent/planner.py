"""Deterministic allocation: qualification, ranking, clamping and the conservative fallback.

Rule set (reproduces every allocation in dataset/sample_output.csv):
* A pair (ad, scope) qualifies when the scope is eligible, its cap is > 0, the primary
  metric is confirmed, and the secondary metric is *confirmed* and meets the limit.
  Pending, unavailable or failing secondaries are never funded today.
* Ranking: cost_per_outcome ascending; net_value by net value per observed dollar
  descending; max_confirmed_outcomes by outcomes per observed dollar descending.
* Greedy fill in rank order: amount = min(ad/scope cap in force, scope room left,
  shared-cap room left, budget left). A scope cap is shared by all ads in that scope.
"""
from __future__ import annotations

import re
from fractions import Fraction

INF = float("inf")


def money(x: float) -> float | int:
    x = round(float(x) + 0.0, 2)
    return int(x) if x == int(x) else x


def qualifies(row: dict, cap: float) -> tuple[bool, str]:
    p, s = row["primary"], row["secondary"]
    if not row["eligible"]:
        return False, "scope not eligible"
    if cap <= 0:
        return False, "cap is $0"
    if p["status"] != "confirmed" or p["value"] is None:
        return False, f"primary {p['status']}"
    if s["status"] != "confirmed":
        return False, f"secondary {s['status']}"
    if s["meets_limit"] is not True:
        return False, "secondary misses limit"
    if p["name"] == "net_value" and p["_exact"] is not None and p["_exact"] <= 0:
        return False, "non-positive net value"
    return True, "qualifies"


def rank_key(row: dict):
    p = row["primary"]
    spend = Fraction(str(p["spend_usd"] or 0)) or Fraction(1)
    if p["name"] == "cost_per_outcome":
        return (p["_exact"], -(p["qualifying_outcomes"] or 0))
    if p["name"] == "net_value":
        return (-(p["_exact"] / spend), -p["_exact"])
    return (-(Fraction(p["qualifying_outcomes"] or 0) / spend), -(p["qualifying_outcomes"] or 0))


def qualified_ranked(bundle: dict) -> list[dict]:
    from engine import max_allocation
    out = []
    for row in bundle["table"]:
        cap = max_allocation(bundle["caps"], row["ad_variant_id"], row["scope_id"])
        ok, why = qualifies(row, cap)
        if ok:
            out.append(dict(row, cap=cap))
    return sorted(out, key=rank_key)


class Ledger:
    """Tracks remaining budget, scope room and shared-cap room while allocating."""

    def __init__(self, bundle: dict, groups: list[dict] | None = None):
        caps = bundle["caps"]
        self.caps = caps
        self.budget_left = caps["budget_usd"] or 0.0
        self.scope_left = {sid: (INF if s["max_spend_usd"] is None else s["max_spend_usd"])
                           for sid, s in caps["scopes"].items()}
        self.groups = [dict(g, left=g["max_usd"]) for g in (groups or [])]
        self.used = {}

    def room(self, ad: str, sid: str) -> float:
        from engine import max_allocation
        r = min(max_allocation(self.caps, ad, sid) - self.used.get((ad, sid), 0.0),
                self.scope_left.get(sid, 0.0), self.budget_left)
        for g in self.groups:
            if _in_group(g, ad, sid):
                r = min(r, g["left"])
        return max(0.0, round(r, 2))

    def take(self, ad: str, sid: str, amount: float) -> float:
        amt = min(max(0.0, amount), self.room(ad, sid))
        amt = round(amt, 2)
        if amt <= 0:
            return 0.0
        self.used[(ad, sid)] = self.used.get((ad, sid), 0.0) + amt
        self.scope_left[sid] -= amt
        self.budget_left = round(self.budget_left - amt, 2)
        for g in self.groups:
            if _in_group(g, ad, sid):
                g["left"] -= amt
        return amt


def _in_group(g: dict, ad: str, sid: str) -> bool:
    ads, scopes = g.get("ad_ids") or [], g.get("scope_ids") or []
    return (not ads or ad in ads) and (not scopes or sid in scopes)


def greedy(bundle: dict, groups=None, exclusions=None) -> list[dict]:
    led = Ledger(bundle, groups)
    excl = exclusions or set()
    allocs = []
    for row in qualified_ranked(bundle):
        k = (row["ad_variant_id"], row["scope_id"])
        if k in excl or (None, row["scope_id"]) in excl or (row["ad_variant_id"], None) in excl:
            continue
        amt = led.take(*k, led.room(*k))
        if amt > 0:
            allocs.append({"ad_variant_id": k[0], "scope_id": k[1], "allocation_usd": amt})
    return allocs


# --------------------------------------------------------- model constraints
_WS = re.compile(r"[\s\u00a0]+")
_Q = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-"})


def _norm(s: str) -> str:
    return _WS.sub(" ", (s or "").translate(_Q)).strip().lower()


def grounded(quote: str, sources: list[str]) -> bool:
    q = _norm(quote)
    return len(q) >= 8 and any(q in _norm(s) for s in sources)


def apply_constraints(constraints: list[dict], bundle: dict) -> tuple[list[dict], set, list[dict]]:
    """Turn model-reported constraints into tightening-only caps and exclusions.

    A constraint is applied only if its ``quote`` appears verbatim (whitespace/quote
    normalised) in the question, the brief or an ad-limit reason. Constraints can only
    remove room; they never raise a cap from the database.
    """
    ev = bundle["ev"]
    sources = [ev["request"]["question"], (ev["brief"] or {}).get("text") or ""] + \
              [l["reason"] for l in ev["ad_limits"] + ev["upcoming_ad_limits"]]
    known_ads = {a["ad_id"] for a in ev["campaign_ads"]}
    known_scopes = set(bundle["caps"]["scopes"])
    groups, excl, log = [], set(), []
    for c in constraints or []:
        kind = c.get("kind")
        ads = [a for a in c.get("ad_ids") or [] if a in known_ads]
        scopes = [s for s in c.get("scope_ids") or [] if s in known_scopes]
        ok = grounded(c.get("quote") or "", sources)
        entry = {"kind": kind, "ad_ids": ads, "scope_ids": scopes, "max_usd": c.get("max_usd"),
                 "quote": c.get("quote"), "grounded": ok, "applied": False}
        if ok and kind in ("shared_cap", "ad_cap", "scope_cap") and isinstance(c.get("max_usd"), (int, float)) \
                and c["max_usd"] >= 0 and (ads or scopes):
            groups.append({"ad_ids": ads, "scope_ids": scopes, "max_usd": float(c["max_usd"])})
            entry["applied"] = True
        elif ok and kind == "exclusion" and (ads or scopes):
            for a in ads or [None]:
                for s in scopes or [None]:
                    excl.add((a, s))
            entry["applied"] = True
        log.append(entry)
    return groups, excl, log


def clamp_picks(picks: list[dict], bundle: dict, groups, excl) -> tuple[list[dict], list[dict]]:
    """Apply the model's ranked picks through the cap ledger. Returns (allocations, notes)."""
    from engine import max_allocation
    led = Ledger(bundle, groups)
    rows = {(r["ad_variant_id"], r["scope_id"]): r for r in bundle["table"]}
    allocs, notes = [], []
    for p in sorted(picks or [], key=lambda x: (x.get("rank") or 999)):
        k = (p.get("ad_variant_id"), p.get("scope_id"))
        want = p.get("amount_usd")
        if not isinstance(want, (int, float)) or want <= 0:
            notes.append({"pick": k, "action": "dropped", "why": "amount missing or <= 0"})
            continue
        row = rows.get(k)
        if row is None:
            notes.append({"pick": k, "action": "dropped", "why": "no delivery evidence for this ad in this scope"})
            continue
        if k in excl or (None, k[1]) in excl or (k[0], None) in excl:
            notes.append({"pick": k, "action": "dropped", "why": "excluded by a grounded constraint"})
            continue
        ok, why = qualifies(row, max_allocation(bundle["caps"], *k))
        if not ok:
            notes.append({"pick": k, "action": "dropped", "why": why})
            continue
        got = led.take(*k, float(want))
        if got < want - 0.005:
            notes.append({"pick": k, "action": "clamped", "requested": want, "allocated": got})
        if got > 0:
            prev = next((a for a in allocs if (a["ad_variant_id"], a["scope_id"]) == k), None)
            if prev:
                prev["allocation_usd"] = round(prev["allocation_usd"] + got, 2)
            else:
                allocs.append({"ad_variant_id": k[0], "scope_id": k[1], "allocation_usd": got})
    return allocs, notes
