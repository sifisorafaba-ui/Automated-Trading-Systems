"""Turn a raw calendar event into what the trading engine needs: impact, category, affected
instruments and the blackout window around it.

Rules (deterministic, provisional - review with real data):
* Impact: providers say "High" / "3" / "***" / "bull3" ...; all are normalised to low / medium /
  high. An unrecognised value becomes medium: shown, but not blocking.
* Category from the title: rates, central_bank, inflation, employment, growth, other.
* Affected instruments: any USD event affects XAUUSD, US30 and NAS100 (the dollar, US rates
  and US equities drive all three). A non-USD event affects gold only if its title mentions
  gold. Providers' own instrument lists are kept as well.
* Blackout: the risk limits' before/after minutes, widened for event types that move markets
  for longer (rate decisions and central-bank events: 60 min after; jobs and inflation data:
  45 min after). Only HIGH impact events block trading.
"""

import re

from app.domain import CanonicalInstrument, NewsImpact

ALL = [c.value for c in CanonicalInstrument]

_CATEGORIES: list[tuple[str, re.Pattern]] = [
    ("rates", re.compile(r"interest rate|rate decision|fed funds|fomc statement|"
                         r"federal funds|monetary policy (decision|statement)", re.I)),
    ("central_bank", re.compile(r"fomc|fed chair|powell|federal reserve|central bank|"
                                r"press conference|minutes|testimony|speaks", re.I)),
    ("inflation", re.compile(r"\bcpi\b|\bpce\b|\bppi\b|inflation|price index", re.I)),
    ("employment", re.compile(r"non[- ]?farm|nfp|payroll|unemployment|jobless|employment|"
                              r"\badp\b|jolts|average hourly earnings", re.I)),
    ("growth", re.compile(r"\bgdp\b|retail sales|\bism\b|\bpmi\b|durable goods|"
                          r"industrial production|consumer confidence|housing starts", re.I)),
]

# (minutes before, minutes after) at least, per category. Combined with the risk limits' own
# window by taking the larger of each side.
CATEGORY_WINDOWS = {
    "rates": (30, 60),
    "central_bank": (30, 60),
    "employment": (30, 45),
    "inflation": (30, 45),
}

_IMPACT_WORDS = {
    "high": NewsImpact.HIGH, "3": NewsImpact.HIGH, "***": NewsImpact.HIGH,
    "bull3": NewsImpact.HIGH, "red": NewsImpact.HIGH,
    "medium": NewsImpact.MEDIUM, "moderate": NewsImpact.MEDIUM, "2": NewsImpact.MEDIUM,
    "**": NewsImpact.MEDIUM, "bull2": NewsImpact.MEDIUM, "orange": NewsImpact.MEDIUM,
    "low": NewsImpact.LOW, "1": NewsImpact.LOW, "*": NewsImpact.LOW, "bull1": NewsImpact.LOW,
    "yellow": NewsImpact.LOW, "holiday": NewsImpact.LOW, "0": NewsImpact.LOW,
}


def impact(raw) -> NewsImpact:
    if isinstance(raw, NewsImpact):
        return raw
    return _IMPACT_WORDS.get(str(raw).strip().lower(), NewsImpact.MEDIUM)


def category(title: str) -> str:
    for name, pattern in _CATEGORIES:
        if pattern.search(title or ""):
            return name
    return "other"


def affected_instruments(currency: str | None, title: str,
                         provider_list: list[str] | None = None) -> list[str]:
    out = set(provider_list or [])
    if (currency or "").upper() == "USD":
        out.update(ALL)
    elif re.search(r"\bgold\b", title or "", re.I):
        out.add(CanonicalInstrument.XAUUSD.value)
    return sorted(x for x in out if x in ALL)


def window(cat: str | None, before_min: int, after_min: int) -> tuple[int, int]:
    b, a = CATEGORY_WINDOWS.get(cat or "", (0, 0))
    return max(before_min, b), max(after_min, a)
