"""Candlestick patterns on one completed bar (using the previous bar and ATR).

Thresholds are deliberately plain and listed here so backtests can tune them:
* engulfing: previous body opposite colour, current body covers it and is larger.
* pin bar: tail >= 2/3 of the range, body <= 1/3, range >= 0.5 ATR.
* rejection: tail >= 2x body and >= half the range, close in the favourable half
  (weaker than a pin bar; not reported when a pin bar is).
* momentum: body >= 70% of the range and range >= 1.5 ATR.
"""

import pandas as pd

PIN_TAIL, PIN_BODY, PIN_MIN_ATR = 2 / 3, 1 / 3, 0.5
REJECT_TAIL_BODY, REJECT_TAIL_RANGE = 2.0, 0.5
MOMENTUM_BODY, MOMENTUM_ATR = 0.7, 1.5


def patterns_at(df: pd.DataFrame, i: int, atr_value: float | None) -> list[str]:
    if i < 1 or i >= len(df):
        return []
    o, h, low, c = (float(df[col].iloc[i]) for col in ("open", "high", "low", "close"))
    po, pc = float(df["open"].iloc[i - 1]), float(df["close"].iloc[i - 1])
    rng = h - low
    if rng <= 0:
        return []
    body = abs(c - o)
    upper, lower = h - max(o, c), min(o, c) - low
    atr_ok = atr_value is not None and atr_value == atr_value and atr_value > 0
    out: list[str] = []

    if pc < po and c > o and o <= pc and c >= po and body > abs(pc - po):
        out.append("bullish_engulfing")
    if pc > po and c < o and o >= pc and c <= po and body > abs(pc - po):
        out.append("bearish_engulfing")

    big_enough = not atr_ok or rng >= PIN_MIN_ATR * atr_value
    pin_bull = lower >= PIN_TAIL * rng and body <= PIN_BODY * rng and big_enough
    pin_bear = upper >= PIN_TAIL * rng and body <= PIN_BODY * rng and big_enough
    if pin_bull:
        out.append("bullish_pin_bar")
    if pin_bear:
        out.append("bearish_pin_bar")
    mid = low + rng / 2
    if (not pin_bull and lower >= REJECT_TAIL_BODY * body and lower >= REJECT_TAIL_RANGE * rng
            and c >= mid):
        out.append("bullish_rejection")
    if (not pin_bear and upper >= REJECT_TAIL_BODY * body and upper >= REJECT_TAIL_RANGE * rng
            and c <= mid):
        out.append("bearish_rejection")

    if atr_ok and body >= MOMENTUM_BODY * rng and rng >= MOMENTUM_ATR * atr_value:
        out.append("bullish_momentum" if c > o else "bearish_momentum")
    return out
