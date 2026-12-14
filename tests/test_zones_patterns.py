from datetime import UTC, datetime

import pandas as pd
import pytest

from app.analysis.interfaces import SwingPoint
from app.analysis.patterns import patterns_at
from app.analysis.zones import reference_levels, swing_zones
from app.domain import Timeframe, ZoneType
from app.market_data.sessions import active_sessions


def bars(rows, start="2026-03-02", freq="h"):
    idx = pd.date_range(start, periods=len(rows), freq=freq, tz="UTC")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)


def sp(df, i, price, kind):
    return SwingPoint(df.index[i], df.index[min(i + 3, len(df) - 1)], price, kind)


# ---- zones -----------------------------------------------------------------------------
def test_swing_clustering_and_side():
    df = bars([(105, 106, 104, 105)] * 30)
    swings = [sp(df, 2, 100.0, "low"), sp(df, 8, 100.3, "low"), sp(df, 14, 110.0, "high")]
    zones = swing_zones(df, swings, atr_value=1.0)
    assert len(zones) == 2
    support, resistance = zones
    assert (support.zone_type, support.strength) == (ZoneType.SUPPORT, 2)
    assert support.price_low == 100.0 and support.price_high == 100.3
    assert (resistance.zone_type, resistance.strength) == (ZoneType.RESISTANCE, 1)


def test_resistance_break_and_retest():
    rows = [(100, 101, 99, 100)] * 10           # below 110
    rows += [(100, 111.5, 100, 111.5)]          # i=10: closes above -> broken
    rows += [(111.5, 113, 111, 112.5)] * 3
    rows += [(112.5, 112.6, 109.8, 111.0)]      # i=14: dips into zone, closes above -> retest
    rows += [(111, 112, 110.5, 111.5)] * 5
    df = bars(rows)
    zone = swing_zones(df, [sp(df, 3, 110.0, "high"), sp(df, 5, 110.1, "high")], 1.0)[0]
    assert zone.broken_at == df.index[10]
    assert zone.retested_at == df.index[14]
    assert zone.strength == 2                   # still the swing count after a break
    assert zone.zone_type is ZoneType.SUPPORT   # role reversal: now below price


def test_previous_day_uses_broker_day():
    # H1 bars across three broker days for a UTC+2 server (day starts 22:00 UTC).
    idx = pd.date_range("2026-03-02 22:00", "2026-03-05 03:00", freq="h", tz="UTC")
    df = pd.DataFrame({"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0}, index=idx)
    day2 = (idx >= "2026-03-03 22:00") & (idx < "2026-03-04 22:00")
    df.loc[day2, "high"] = 150.0
    df.loc[day2, "low"] = 50.0
    df.loc["2026-03-03 21:00", "high"] = 999.0   # last hour of broker day 1, not day 2
    levels = {z.source: z.price_low for z in reference_levels(df, Timeframe.H1, 120)}
    assert levels["prev_day_high"] == 150.0 and levels["prev_day_low"] == 50.0


def test_daily_frame_prev_day_is_last_bar():
    idx = pd.date_range("2026-03-02 22:00", periods=10, freq="D", tz="UTC")
    df = pd.DataFrame({"open": 1.0, "high": range(10, 20), "low": range(0, 10),
                       "close": 1.0}, index=idx)
    levels = {z.source: z.price_low for z in reference_levels(df, Timeframe.D1, 120)}
    assert levels["prev_day_high"] == 19 and levels["prev_day_low"] == 9


# ---- sessions --------------------------------------------------------------------------
@pytest.mark.parametrize("at,expected", [
    (datetime(2026, 7, 15, 12, 30, tzinfo=UTC), {"london", "new_york"}),   # NY on EDT
    (datetime(2026, 12, 15, 12, 30, tzinfo=UTC), {"london"}),              # NY on EST
    (datetime(2026, 12, 15, 14, 30, tzinfo=UTC), {"london", "new_york", "us_cash"}),
    (datetime(2026, 12, 15, 1, 0, tzinfo=UTC), {"asia"}),
    (datetime(2026, 12, 12, 12, 0, tzinfo=UTC), set()),                    # Saturday
])
def test_active_sessions_follow_local_time(at, expected):
    assert set(active_sessions(at)) == expected


# ---- patterns --------------------------------------------------------------------------
@pytest.mark.parametrize("prev,cur,expected", [
    ((105, 106, 100, 101), (100, 107, 99.5, 106.5), "bullish_engulfing"),
    ((100, 106, 99, 105), (105.5, 106, 98, 99), "bearish_engulfing"),
    ((100, 101, 99, 100), (100, 100.6, 94, 100.4), "bullish_pin_bar"),
    ((100, 101, 99, 100), (100, 106, 99.4, 99.6), "bearish_pin_bar"),
    ((100, 101, 99, 100), (100, 108, 99.8, 107.8), "bullish_momentum"),
    # lower wick 2.2 of a 4.0 range: a rejection, but short of a pin bar's 2/3
    ((100, 101, 99, 100), (101, 102.8, 98.8, 101.8), "bullish_rejection"),
])
def test_patterns(prev, cur, expected):
    df = bars([prev, cur])
    assert expected in patterns_at(df, 1, atr_value=4.0)


def test_no_pattern_on_plain_bar():
    df = bars([(100, 101, 99, 100.5), (100.5, 101.5, 100, 101)])
    assert patterns_at(df, 1, atr_value=4.0) == []
