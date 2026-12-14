"""Swing points, market structure, BOS / CHoCH and per-timeframe bias.

Rules (deterministic, documented so they can be tested and later tuned by backtest):

Swing high at bar i: high[i] is strictly above the `k` highs before it and not below the `k`
highs after it. It is only *known* at bar i+k (`confirmed_at`). Swing lows mirror this.

Labels: each swing high is HH or LH versus the previous swing high; each swing low HL or LL
versus the previous swing low. Structure = HH_HL, LH_LL, range (mixed) or unknown.

Breaks, on closes only, against the most recent confirmed, unbroken swing:
* close above it -> bullish break; close below the swing low -> bearish break.
* a break in the current trend's direction is a BOS; against it a CHoCH (trend flips).
* the first break (no trend yet) is a BOS and sets the trend.

Bias: NEUTRAL with no break yet; RANGING when price is consolidating (recent range small
versus ATR) or when the swing structure still contradicts the trend just after a CHoCH;
otherwise the trend.
"""

import numpy as np
import pandas as pd

from app.analysis.interfaces import StructureEvent, SwingPoint
from app.domain import Bias, Direction


def find_swings(df: pd.DataFrame, k: int = 3) -> list[SwingPoint]:
    h = pd.Series(df["high"].to_numpy(float))
    lo = pd.Series(df["low"].to_numpy(float))
    highs, lows = h.to_numpy(), lo.to_numpy()
    idx = df.index
    # max/min of the k bars before (shift 1) and the k bars after (shift -k) each bar;
    # NaN at the edges makes those comparisons False, as in a bar-by-bar loop.
    is_high = (h > h.rolling(k).max().shift(1)) & (h >= h.rolling(k).max().shift(-k))
    is_low = (lo < lo.rolling(k).min().shift(1)) & (lo <= lo.rolling(k).min().shift(-k))
    raw: list[tuple[int, str, float]] = []
    for i in np.flatnonzero((is_high | is_low).to_numpy()):
        if is_high.iat[i]:
            raw.append((i, "high", highs[i]))
        if is_low.iat[i]:
            raw.append((i, "low", lows[i]))
    out: list[SwingPoint] = []
    prev: dict[str, float] = {}
    for i, kind, price in raw:
        label = None
        if kind in prev:
            if kind == "high":
                label = "HH" if price > prev[kind] else "LH"
            else:
                label = "HL" if price > prev[kind] else "LL"
        prev[kind] = price
        out.append(SwingPoint(time=idx[i], confirmed_at=idx[i + k], price=float(price),
                              kind=kind, label=label))
    return out


def structure_label(swings: list[SwingPoint]) -> str:
    last_high = next((s for s in reversed(swings) if s.kind == "high" and s.label), None)
    last_low = next((s for s in reversed(swings) if s.kind == "low" and s.label), None)
    if last_high is None or last_low is None:
        return "unknown"
    pair = (last_high.label, last_low.label)
    if pair == ("HH", "HL"):
        return "HH_HL"
    if pair == ("LH", "LL"):
        return "LH_LL"
    return "range"


def find_breaks(df: pd.DataFrame, swings: list[SwingPoint]) -> tuple[list[StructureEvent], Bias]:
    closes = df["close"].to_numpy(float)
    idx = df.index
    pending = sorted(swings, key=lambda s: s.confirmed_at)
    p = 0
    active_high: SwingPoint | None = None
    active_low: SwingPoint | None = None
    trend = Bias.NEUTRAL
    events: list[StructureEvent] = []
    for i, t in enumerate(idx):
        while p < len(pending) and pending[p].confirmed_at <= t:
            s = pending[p]
            if s.kind == "high":
                active_high = s
            else:
                active_low = s
            p += 1
        c = closes[i]
        if active_high is not None and c > active_high.price:
            kind = "CHOCH" if trend is Bias.BEARISH else "BOS"
            events.append(StructureEvent(kind, Direction.BUY, active_high.price,
                                         active_high.time, t))
            trend, active_high = Bias.BULLISH, None
        elif active_low is not None and c < active_low.price:
            kind = "CHOCH" if trend is Bias.BULLISH else "BOS"
            events.append(StructureEvent(kind, Direction.SELL, active_low.price,
                                         active_low.time, t))
            trend, active_low = Bias.BEARISH, None
    return events, trend


def is_consolidating(df: pd.DataFrame, atr_value: float | None, lookback: int = 20,
                     atr_mult: float = 3.0) -> bool:
    if atr_value is None or np.isnan(atr_value) or len(df) < lookback:
        return False
    recent = df.iloc[-lookback:]
    return float(recent["high"].max() - recent["low"].min()) <= atr_mult * atr_value


def bias_from(trend: Bias, structure: str, consolidating: bool) -> Bias:
    if trend is Bias.NEUTRAL:
        return Bias.NEUTRAL
    if consolidating:
        return Bias.RANGING
    if (trend is Bias.BULLISH and structure == "LH_LL") or (
            trend is Bias.BEARISH and structure == "HH_HL"):
        return Bias.RANGING  # just after a CHoCH: wait for structure to confirm
    return trend
