"""(5) Trading Signal Engine — applies a versioned strategy to a MultiTimeframeView.

Output is always a decision:
* NoTrade(reason, stage): nothing to act on (no alignment, no setup, waiting for trigger...).
* SignalCandidate with rejection_reason=None: every strategy rule passed -> CONFIRMED signal.
* SignalCandidate with rejection_reason set: a setup and trigger existed but the trade failed a
  check (stop too wide, target blocked, R:R too low) -> stored as a REJECTED signal for audit.
Indicators confirm; they never trigger an entry on their own.
"""

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from app.analysis.interfaces import MultiTimeframeView
from app.domain import Direction, Timeframe


@dataclass(frozen=True)
class SymbolContext:
    symbol: str
    digits: int
    stops_level_points: int = 0
    min_risk_reward: Decimal = Decimal("2.0")
    server_offset_min: int = 0       # broker standard offset, for weekend-aware freshness
    dst_rule: str = "none"

    @property
    def point(self) -> float:
        return 10.0 ** -self.digits


@dataclass(frozen=True)
class SignalCandidate:
    signal_uid: str
    direction: Direction
    setup_type: str
    setup_time: datetime          # M15 bar that completed the setup
    trigger_timeframe: Timeframe
    trigger_bar_time: datetime    # M5 bar that confirmed the entry
    entry_price: Decimal
    stop_loss: Decimal
    take_profit: Decimal | None
    risk_reward: Decimal | None
    m15_setup_confirmed: bool
    m5_entry_confirmed: bool
    score: Decimal | None = None
    rejection_reason: str | None = None
    decision_inputs: dict = field(default_factory=dict)


@dataclass(frozen=True)
class NoTrade:
    reason: str    # e.g. "htf_not_aligned", "no_m15_setup", "waiting_for_m5_trigger"
    stage: str     # data | htf | setup | trigger
    details: dict = field(default_factory=dict)


class Strategy(Protocol):
    name: str
    version: int

    def evaluate(self, view: MultiTimeframeView, ctx: SymbolContext, now: datetime,
                 parameters: dict | None = None) -> SignalCandidate | NoTrade: ...


def opportunity_key(symbol: str, direction: str, setup_type: str, setup_time) -> str:
    """One identity for a setup whichever strategy trades it."""
    return f"{symbol}:{direction}:{setup_type}:{setup_time:%Y%m%dT%H%M}"
