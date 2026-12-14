"""(3) Technical Analysis Engine and (4) Multi-Timeframe Analysis Engine.

Pure functions over completed-bar DataFrames: no I/O, no clock, fully deterministic, so the
same inputs always give the same output in live trading, backtests and unit tests.

Frame convention: DatetimeIndex of bar open times (UTC, ascending, unique), float columns
open/high/low/close (+ tick_volume, spread_points). Only completed bars.

No look-ahead: anything reported "as of" bar i uses bars <= i only. A swing point needs
`swing_lookback` bars on its right to exist, so it becomes known at `confirmed_at`, not at its
own bar; structure breaks are evaluated on closes only.
"""

from dataclasses import dataclass, field
from typing import Protocol

import pandas as pd

from app.domain import Bias, Direction, Timeframe, ZoneType


@dataclass(frozen=True)
class SwingPoint:
    time: pd.Timestamp          # bar that made the high/low
    confirmed_at: pd.Timestamp  # first bar at which the swing is known
    price: float
    kind: str                   # high | low
    label: str | None = None    # HH | LH | HL | LL relative to the previous swing of same kind


@dataclass(frozen=True)
class StructureEvent:
    kind: str                   # BOS | CHOCH
    direction: Direction        # BUY = bullish break, SELL = bearish break
    level: float                # the swing price that was broken
    swing_time: pd.Timestamp
    time: pd.Timestamp          # bar whose close broke the level


@dataclass(frozen=True)
class Zone:
    zone_type: ZoneType         # relative to the current close
    price_low: float
    price_high: float
    source: str                 # swing | prev_day_high | prev_week_low | session_london_high ...
    strength: int               # touches (swings) or 1 for reference levels
    first_seen: pd.Timestamp
    last_touched: pd.Timestamp | None = None
    broken_at: pd.Timestamp | None = None
    retested_at: pd.Timestamp | None = None

    @property
    def mid(self) -> float:
        return (self.price_low + self.price_high) / 2


@dataclass(frozen=True)
class TimeframeAnalysis:
    timeframe: Timeframe
    analyzer_version: str
    as_of: pd.Timestamp         # open time of the last bar used
    close: float
    bias: Bias
    trend: Bias                 # from the last BOS/CHoCH only
    structure: str              # HH_HL | LH_LL | range | unknown
    last_bos: StructureEvent | None
    last_choch: StructureEvent | None
    swings: list[SwingPoint]
    events: list[StructureEvent]
    zones: list[Zone]
    indicators: dict[str, float | None]
    patterns: list[str] = field(default_factory=list)  # on the last bar
    notes: list[str] = field(default_factory=list)     # e.g. "consolidation", "warmup"

    @property
    def swing_high(self) -> SwingPoint | None:
        return next((s for s in reversed(self.swings) if s.kind == "high"), None)

    @property
    def swing_low(self) -> SwingPoint | None:
        return next((s for s in reversed(self.swings) if s.kind == "low"), None)


@dataclass(frozen=True)
class MultiTimeframeView:
    by_timeframe: dict[Timeframe, TimeframeAnalysis]
    htf_bias: Bias  # D1/H4/H1 combined; NEUTRAL when they conflict
    aligned: bool
    frames: dict[Timeframe, pd.DataFrame] = field(default_factory=dict)  # bars behind each
    reason: str = ""  # why the HTF bias is what it is


class TechnicalAnalyzer(Protocol):
    version: str

    def analyze(self, bars: pd.DataFrame, timeframe: Timeframe,
                server_offset_min: int = 0, dst_rule: str = "none") -> TimeframeAnalysis: ...


class MultiTimeframeAnalyzer(Protocol):
    def analyze(self, frames: dict[Timeframe, pd.DataFrame]) -> MultiTimeframeView: ...
