"""Match a broker's symbol list to the canonical instruments.

Brokers name the same CFD differently (XAUUSD / XAUUSDm / GOLD.r, US30 / US30.cash / DJ30 /
WS30, NAS100 / USTEC / US100 ...). Discovery ranks candidates and picks the best tradable one;
the operator can always override with a manual mapping, which discovery never replaces.
"""

import re
from dataclasses import dataclass

from app.brokers.interfaces import SymbolSpec
from app.domain import CanonicalInstrument

# Base names, most common first. Order is used as a tie-breaker.
ALIASES: dict[CanonicalInstrument, tuple[str, ...]] = {
    CanonicalInstrument.XAUUSD: ("XAUUSD", "GOLD"),
    CanonicalInstrument.US30: ("US30", "DJ30", "WS30", "DJI30", "USA30", "DOW30", "DJIA",
                               "WALLST30"),
    CanonicalInstrument.NAS100: ("NAS100", "USTEC", "US100", "NDX100", "NQ100", "USTECH",
                                 "NSDQ100", "NASDAQ100", "USTECH100"),
}

# Leftovers after the base name that still mean "the plain cash CFD". Anything else (digits,
# FUT, expiry codes such as Z5) is treated as a dated/futures contract and never auto-picked.
_OK_SUFFIX = re.compile(r"^(M|C|R|Z|PRO|ECN|RAW|STD|CASH|SPOT|PLUS|MICRO|MINI)?$")

SYMBOL_TRADE_MODE_DISABLED = 0
SYMBOL_TRADE_MODE_FULL = 4


def _norm(name: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", name.upper())


@dataclass(frozen=True)
class Candidate:
    spec: SymbolSpec
    score: int
    why: str


def rank(instrument: CanonicalInstrument, symbols: list[SymbolSpec]) -> list[Candidate]:
    """Best first. Disabled, futures-like and wrong-currency symbols are excluded."""
    out: list[Candidate] = []
    aliases = ALIASES[instrument]
    for spec in symbols:
        raw_upper = spec.symbol.upper()
        n = _norm(spec.symbol)
        for alias_pos, alias in enumerate(aliases):
            if not n.startswith(alias):
                continue
            rest = n[len(alias):]
            if not _OK_SUFFIX.match(rest):
                continue
            if spec.trade_mode == SYMBOL_TRADE_MODE_DISABLED:
                continue
            if spec.profit_currency and spec.profit_currency.upper() != "USD":
                continue
            score = 1000
            score -= alias_pos * 50          # prefer the most common name
            score -= len(rest) * 10          # prefer the shortest suffix
            if raw_upper != n:
                score -= 5                   # punctuation such as "US30.cash"
            if spec.trade_mode == SYMBOL_TRADE_MODE_FULL:
                score += 100                 # fully tradable beats close-only/long-only
            out.append(Candidate(spec, score, f"alias={alias} suffix={rest or '-'}"))
            break
    return sorted(out, key=lambda c: (-c.score, c.spec.symbol))


def discover(instrument: CanonicalInstrument, symbols: list[SymbolSpec]) -> Candidate | None:
    ranked = rank(instrument, symbols)
    return ranked[0] if ranked else None
