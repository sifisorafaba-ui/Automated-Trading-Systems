"""Every strategy the system knows, and whether it may ever be switched on.

Change `edge_shown` only together with a recorded test that passed its pre-written pass mark.

`tradable` is a decision made in code, after validation, not on the dashboard: a strategy that
failed its test can be shown and compared but not enabled.
"""

from dataclasses import dataclass

from app.strategies import early_entry, mtf_price_action


@dataclass(frozen=True)
class StrategyInfo:
    name: str
    title: str
    rules_version: str
    summary: str
    tradable: bool
    why_not: str | None = None
    evidence: str = ""
    edge_shown: bool = False        # out-of-sample evidence of a positive result after costs


STRATEGIES: dict[str, StrategyInfo] = {s.name: s for s in (
    StrategyInfo(
        mtf_price_action.NAME, "Strict entry", mtf_price_action.RULES_VERSION,
        "D1, H4 and H1 agree, a setup on M15, confirmed by a completed M5 candle.", True,
        evidence="Three-year retest: no evidence of an edge (average about 0R). Demo only."),
    StrategyInfo(
        early_entry.NAME, "Early entry", early_entry.RULES_VERSION,
        "The same setups, entered while the M5 candle is still forming.", False,
        why_not="failed its test on 2025-2026 data (docs/EARLY_ENTRY_PLAN.md)",
        evidence="Held-out test: +0.08R per trade, not distinguishable from zero and below "
                 "strict entry."),
)}


def why_not_tradable(name: str) -> str | None:
    info = STRATEGIES.get(name)
    if info is None:
        return "unknown strategy"
    return None if info.tradable else info.why_not
