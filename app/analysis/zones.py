"""Support / resistance.

Swing zones: confirmed swing prices that lie within `cluster_atr` x ATR of each other are
merged into one zone; strength = number of swings in it. A zone formed mostly by swing highs
starts as resistance and is *broken* by the first later close above it; then *retested* by the
first bar that trades back into it and closes above it again (mirror for support).

Reference levels: previous broker-day and broker-week high/low, and the last completed
Asia / London / New York session highs/lows (intraday timeframes only).

Zone type (support/resistance) is always relative to the current close.
"""

import numpy as np
import pandas as pd

from app.analysis.interfaces import SwingPoint, Zone
from app.domain import Timeframe, ZoneType
from app.market_data.servertime import server_days
from app.market_data.service import TF_SECONDS
from app.market_data.sessions import SESSIONS, last_completed_range

INTRADAY = (Timeframe.H1, Timeframe.M15, Timeframe.M5)


def _side(price_low: float, price_high: float, close: float) -> ZoneType:
    return ZoneType.SUPPORT if (price_low + price_high) / 2 <= close else ZoneType.RESISTANCE


def swing_zones(df: pd.DataFrame, swings: list[SwingPoint], atr_value: float,
                cluster_atr: float = 0.5, min_width_atr: float = 0.1,
                max_swings: int = 80) -> list[Zone]:
    if not swings or not atr_value or atr_value != atr_value:  # NaN check
        return []
    recent = sorted(swings[-max_swings:], key=lambda s: s.price)
    tol = cluster_atr * atr_value
    clusters: list[list[SwingPoint]] = [[recent[0]]]
    for s in recent[1:]:
        if s.price - clusters[-1][0].price <= tol:
            clusters[-1].append(s)
        else:
            clusters.append([s])

    close = float(df["close"].iloc[-1])
    idx = df.index
    closes = df["close"].to_numpy(float)
    highs, lows = df["high"].to_numpy(float), df["low"].to_numpy(float)
    zones = []
    for c in clusters:
        lo, hi = min(s.price for s in c), max(s.price for s in c)
        if hi - lo < min_width_atr * atr_value:
            pad = (min_width_atr * atr_value - (hi - lo)) / 2
            lo, hi = lo - pad, hi + pad
        formed_as_resistance = sum(s.kind == "high" for s in c) >= len(c) / 2
        first_seen = min(s.confirmed_at for s in c)
        last_touch = max(s.time for s in c)

        start = idx.searchsorted(last_touch, side="right")   # first bar after the last touch
        after = closes[start:]
        crossed = np.flatnonzero(after > hi if formed_as_resistance else after < lo)
        broken_at = retested_at = None
        if len(crossed):
            b = start + crossed[0]
            broken_at = idx[b]
            later_c, later_h, later_l = closes[b + 1:], highs[b + 1:], lows[b + 1:]
            hit = np.flatnonzero((later_l <= hi) & (later_c > hi) if formed_as_resistance
                                 else (later_h >= lo) & (later_c < lo))
            retested_at = idx[b + 1 + hit[0]] if len(hit) else None

        zones.append(Zone(_side(lo, hi, close), float(lo), float(hi), "swing", len(c),
                          first_seen, last_touch, broken_at, retested_at))
    return zones


def reference_levels(df: pd.DataFrame, tf: Timeframe, server_offset_min: int,
                     dst_rule: str = "none") -> list[Zone]:
    if df.empty:
        return []
    close = float(df["close"].iloc[-1])
    as_of = df.index[-1]
    out: list[Zone] = []

    def level(price: float, source: str, seen) -> None:
        out.append(Zone(_side(price, price, close), float(price), float(price), source, 1,
                        seen))

    days = server_days(df.index, server_offset_min, dst_rule)
    day_hi = df["high"].groupby(days).max()
    day_lo = df["low"].groupby(days).min()
    # On D1 the last bar is a completed day; on lower timeframes the last day is in progress.
    prev_day_pos = -1 if tf is Timeframe.D1 else -2
    if len(day_hi) >= -prev_day_pos:
        level(day_hi.iloc[prev_day_pos], "prev_day_high", day_hi.index[prev_day_pos])
        level(day_lo.iloc[prev_day_pos], "prev_day_low", day_lo.index[prev_day_pos])

    if tf in (Timeframe.D1, Timeframe.H4, Timeframe.H1):
        weeks = days - pd.to_timedelta(days.day_of_week, unit="D")
        wk_hi = df["high"].groupby(weeks).max()
        wk_lo = df["low"].groupby(weeks).min()
        if len(wk_hi) >= 2:
            level(wk_hi.iloc[-2], "prev_week_high", wk_hi.index[-2])
            level(wk_lo.iloc[-2], "prev_week_low", wk_lo.index[-2])

    if tf in INTRADAY:
        for name in ("asia", "london", "new_york"):
            r = last_completed_range(df, SESSIONS[name], TF_SECONDS[tf], as_of)
            if r:
                hi, lo, end = r
                level(hi, f"session_{name}_high", pd.Timestamp(end))
                level(lo, f"session_{name}_low", pd.Timestamp(end))
    return out


def nearest(zones: list[Zone], close: float, per_side: int = 6) -> list[Zone]:
    """Keep the closest swing zones on each side; reference levels are always kept."""
    ref = [z for z in zones if z.source != "swing"]
    swing = [z for z in zones if z.source == "swing"]
    below = sorted((z for z in swing if z.zone_type is ZoneType.SUPPORT),
                   key=lambda z: close - z.mid)[:per_side]
    above = sorted((z for z in swing if z.zone_type is ZoneType.RESISTANCE),
                   key=lambda z: z.mid - close)[:per_side]
    return sorted(below + above, key=lambda z: z.mid) + ref
