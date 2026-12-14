"""Deterministic description of a completed A/B test (varied / held_fixed lists).

``varied`` combines (a) explicit change sentences from ``changed_element`` and (b) a
diff of the arms' served ads (copy, CTA label, media type/file). Several records only say
"the planned comparison changed the presentation" and tell the analyst to verify the
treatment in the catalog, so (b) is what actually identifies the change.
"""
from __future__ import annotations

import re

_BOILER = re.compile(
    r"^(This is the .* (control|treatment)\b|The caption opens with|The button reads|The ad has no CTA label|"
    r"Arm [AB] (contains|is)|Both arms shared|The .* (control|treatment) ran|.* ran this ad|Use the .* to verify|"
    r"The planned comparison changed the presentation|The incumbent retains|The traffic handoff also reports)", re.I)


def sentences(text: str) -> list[str]:
    """Split on sentence ends that are outside “curly” or "straight" quotes."""
    out, buf, depth, straight = [], [], 0, False
    t = text or ""
    for i, ch in enumerate(t):
        buf.append(ch)
        if ch == "“":
            depth += 1
        elif ch == "”":
            depth = max(0, depth - 1)
        elif ch == '"':
            straight = not straight
        if ch in ".!?" and depth == 0 and not straight and (i + 1 == len(t) or t[i + 1] == " "):
            s = "".join(buf).strip()
            if s:
                out.append(s)
            buf = []
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


def _add(out: list[str], s: str):
    s = s.strip().rstrip(".").strip()
    if s and s.lower() not in {x.lower() for x in out}:
        out.append(s)


def ad_diff(arm_ads: list[dict]) -> list[str]:
    """What differs between the served ads of the arms (one ad per arm expected)."""
    if len(arm_ads) < 2 or any(a is None for a in arm_ads):
        return []
    a, b = arm_ads[0], arm_ads[1]
    out = []
    if a["ad_id"] == b["ad_id"]:
        return [f"no catalog difference: both arms served {a['ad_id']}; the changed element cannot be "
                "identified from the catalog"]
    if (a.get("ad_copy") or "").strip() != (b.get("ad_copy") or "").strip():
        out.append("ad copy")
    if (a.get("cta") or "") != (b.get("cta") or ""):
        out.append(f"CTA label “{a.get('cta') or 'none'}” vs “{b.get('cta') or 'none'}”")
    ma, mb = (a.get("media_path") or "").strip(), (b.get("media_path") or "").strip()
    if ma != mb:
        ka, kb = _kind(ma), _kind(mb)
        out.append(f"attachment {ka} vs {kb}" if ka != kb else f"{ka} creative")
    return out


def _kind(path: str) -> str:
    if not path:
        return "text only"
    return "video" if path.lower().endswith(".mp4") else ("image carousel" if "\n" in path else "image")


def varied(arm_rows: list[dict], arm_ads: list[dict] | None = None) -> list[str]:
    out: list[str] = []
    for r in arm_rows:
        for s in sentences(r.get("changed_element", "")):
            if not _BOILER.match(s):
                _add(out, s)
    for d in ad_diff(arm_ads or []):
        if not any(d.split()[0].lower() in x.lower() for x in out):
            _add(out, d)
    return out or ["presentation (see arm ads)"]


_QUOTED = re.compile(r"“[^”]*”|\"[^\"]*\"")
_MULTI = re.compile(r"\bboth\b|\band\b|\bplus\b|\bas well as\b|,", re.I)


def isolates(varied_items: list[str]) -> bool:
    """True only if the test changed exactly one identifiable element.

    Quoted copy is ignored when counting, so "The caption adds “A and B”" is one change,
    while "The product image changed in both cup composition and featured flavor" is two.
    """
    items = [v for v in varied_items if not v.startswith("no catalog difference") and v != "presentation (see arm ads)"]
    if len(items) != 1:
        return False
    return not _MULTI.search(_QUOTED.sub("", items[0]))


def held_fixed(arm_rows: list[dict]) -> list[str]:
    for r in arm_rows:
        sents = sentences(r.get("held_fixed", ""))
        if not sents:
            continue
        items: list[str] = []
        first = re.sub(r"^(Both arms shared|Design controls and observed settings:)\s*", "", sents[0], flags=re.I).rstrip(".")
        for p in re.split(r",\s*(?:and\s+)?|\s+and\s+(?=[a-z])", first):
            _add(items, p)
        for extra in sents[1:]:
            if not re.match(r"^The .* (control|treatment) ran", extra):
                _add(items, extra)
        return items
    return []
