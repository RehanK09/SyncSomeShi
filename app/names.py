"""Filename helpers (no I/O, always loaded)."""
from __future__ import annotations

import re

# "<game title> 11_1_2026 4_00_13 AM"  (Game Bar naming; 24h variant without AM/PM also matches)
_DATE_TAIL = re.compile(
    r"\s+\d{1,2}[_.\-]\d{1,2}[_.\-]\d{4}\s+\d{1,2}[_.]\d{2}[_.]\d{2}(?:\s*[AaPp][Mm])?\s*$"
)
_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def parse_prefix(stem: str) -> str | None:
    """Everything before the trailing date/time. None if the name has no such tail."""
    m = _DATE_TAIL.search(stem)
    if not m:
        return None
    prefix = stem[: m.start()].strip()
    return prefix or None


def safe_folder(name: str) -> str:
    """Make a string usable as a Windows folder name."""
    s = _ILLEGAL.sub("_", name).strip().rstrip(". ")
    if s.upper() in _RESERVED:
        s = "_" + s
    return s or "_"


def match_pattern(text: str, patterns: list[dict]) -> dict | None:
    """Check text (e.g. prefix or full filename stem) against user-defined routing rules."""
    text_lower = text.lower()
    for rule in patterns:
        if not isinstance(rule, dict) or not rule.get("enabled", True):
            continue
        c = rule.get("contains")
        if c and str(c).lower() in text_lower:
            return rule
        sw = rule.get("starts_with")
        if sw and text_lower.startswith(str(sw).lower()):
            return rule
        ew = rule.get("ends_with")
        if ew and text_lower.endswith(str(ew).lower()):
            return rule
        rgx = rule.get("regex")
        if rgx:
            try:
                if re.search(rgx, text, re.IGNORECASE):
                    return rule
            except re.error:
                pass
    return None

