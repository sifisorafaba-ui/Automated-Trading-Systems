import numpy as np
import pandas as pd
import pytest

from app.analysis.engine import InsufficientData, TechnicalAnalysisEngine
from app.analysis.service import snapshot
from app.analysis.structure import find_breaks, find_swings, structure_label
from app.domain import Bias, Direction, Timeframe


def path(*legs: tuple[float, int], start: float = 100.0) -> list[float]:
    """Piecewise-linear close path: each leg moves `delta` over `bars` bars."""
    out = [start]
    for delta, bars in legs:
        step = delta / bars
        out += [out[-1] + step * (i + 1) for i in range(bars)]
    return out


def frame(closes: list[float], freq="h") -> pd.DataFrame:
    c = np.array(closes, dtype=float)
    o = np.r_[c[0], c[:-1]]
    idx = pd.date_range("2026-03-02", periods=len(c), freq=freq, tz="UTC")
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) + 0.2,
                         "low": np.minimum(o, c) - 0.2, "close": c,
                         "tick_volume": 100.0, "spread_points": 10.0}, index=idx)


UPTREND = [(10, 8), (-5, 6)] * 6                  # higher highs and higher lows
DOWNTREND = [(-10, 8), (5, 6)] * 6


def test_swings_are_confirmed_k_bars_later():
    df = frame(path(*UPTREND))
    swings = find_swings(df, k=3)
    assert swings
    for s in swings:
        assert df.index.get_loc(s.confirmed_at) == df.index.get_loc(s.time) + 3


def test_uptrend_structure_and_bos():
    df = frame(path(*UPTREND))
    swings = find_swings(df, 3)
    events, trend = find_breaks(df, swings)
    assert structure_label(swings) == "HH_HL"
    assert trend is Bias.BULLISH
    assert events and all(e.kind == "BOS" and e.direction is Direction.BUY for e in events)


def test_reversal_produces_choch_then_bearish_bias():
    eng = TechnicalAnalysisEngine()
    up = path(*UPTREND)
    after_break = up + path((-40, 10), start=up[-1])[1:]
    a = eng.analyze(frame(after_break), Timeframe.H1)
    assert a.last_choch is not None and a.last_choch.direction is Direction.SELL
    assert a.trend is Bias.BEARISH
    assert a.bias is not Bias.BULLISH

    full = after_break + path(*DOWNTREND, start=after_break[-1])[1:]
    a = eng.analyze(frame(full), Timeframe.H1)
    assert a.structure == "LH_LL"
    assert a.bias is Bias.BEARISH


def test_consolidation_is_ranging():
    # A trend, then a long tight range.
    closes = path(*UPTREND) + [path(*UPTREND)[-1] + (0.3 if i % 2 else -0.3)
                               for i in range(40)]
    a = TechnicalAnalysisEngine().analyze(frame(closes), Timeframe.H1)
    assert a.bias is Bias.RANGING
    assert "consolidation" in a.notes


def test_no_look_ahead_in_structure():
    """Events known at bar n must be exactly the events the full run found up to bar n."""
    rng = np.random.default_rng(7)
    closes = list(1000 + np.cumsum(rng.normal(0, 2, 600)))
    df = frame(closes)
    full_swings = find_swings(df, 3)
    full_events, _ = find_breaks(df, full_swings)
    for n in (150, 300, 451, 599):
        part = df.iloc[:n]
        ev, _ = find_breaks(part, find_swings(part, 3))
        assert ev == [e for e in full_events if e.time <= part.index[-1]]


def test_engine_is_deterministic_and_needs_data():
    df = frame(path(*UPTREND, *DOWNTREND))
    eng = TechnicalAnalysisEngine()
    assert snapshot(eng.analyze(df, Timeframe.H1)) == snapshot(eng.analyze(df, Timeframe.H1))
    with pytest.raises(InsufficientData):
        eng.analyze(df.iloc[:20], Timeframe.H1)


def test_engine_params_override():
    eng = TechnicalAnalysisEngine({"swing_lookback": 5, "unknown_key": 1})
    assert eng.p["swing_lookback"] == 5 and "unknown_key" not in eng.p
