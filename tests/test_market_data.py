from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from app.brokers.mt5_adapter import MT5Adapter
from app.domain import Timeframe
from app.market_data.servertime import (
    dst_active,
    offset_at,
    offsets_for,
    server_to_utc,
    standard_offset,
)
from app.market_data.service import bar_problem, is_aligned, is_fresh, quality_report
from tests.fake_mt5 import RATE_DTYPE, FakeMT5

NOW = datetime(2026, 12, 9, 14, 7, tzinfo=UTC)


# ---- bar rules -------------------------------------------------------------------------
@pytest.mark.parametrize("ohlc,problem", [
    ((10, 12, 9, 11), None),
    ((10, 12, 9, 0), "non-positive price"),
    ((10, 9, 12, 11), "high below low"),
    ((13, 12, 9, 11), "open/close outside high-low range"),
])
def test_bar_price_rules(ohlc, problem):
    assert bar_problem(datetime(2026, 12, 9, 13, tzinfo=UTC), *ohlc, Timeframe.H1, 0,
                       NOW) == problem


def test_bar_time_rules():
    ok = (10, 12, 9, 11)
    assert bar_problem(datetime(2026, 12, 9, 13, 30, tzinfo=UTC), *ok, Timeframe.H1, 0,
                       NOW) == "open time not aligned to timeframe"
    assert bar_problem(datetime(2026, 12, 9, 14, tzinfo=UTC), *ok, Timeframe.H1, 0,
                       NOW) == "bar not yet complete"


def test_alignment_uses_server_time():
    # D1 bars of a UTC+2 server open at 22:00 UTC.
    assert is_aligned(datetime(2026, 12, 8, 22, tzinfo=UTC), Timeframe.D1, 120)
    assert not is_aligned(datetime(2026, 12, 9, 0, tzinfo=UTC), Timeframe.D1, 120)
    assert is_aligned(datetime(2026, 12, 9, 0, tzinfo=UTC), Timeframe.D1, 0)


@pytest.mark.parametrize("last_open,offset,rule,now,fresh", [
    # RCG (UTC+2): last D1 = Friday's (opens Thu 22:00 UTC); Monday morning is still fresh
    ("2026-12-10 22:00", 120, "us", "2026-12-14 09:26", True),
    # ...but on Tuesday morning Monday's bar is missing -> stale
    ("2026-12-10 22:00", 120, "us", "2026-12-15 09:26", False),
    # Exness (UTC+0) has a short Sunday D1 bar
    ("2026-12-13 00:00", 0, "none", "2026-12-14 09:26", True),
    # a missing weekday H1 bar is stale
    ("2026-12-14 05:00", 0, "none", "2026-12-14 09:26", False),
])
def test_freshness_ignores_weekend_gaps_only(last_open, offset, rule, now, fresh):
    tf = Timeframe.D1 if last_open.endswith(("22:00", "00:00")) else Timeframe.H1
    got = is_fresh(datetime.fromisoformat(last_open).replace(tzinfo=UTC), tf,
                   datetime.fromisoformat(now).replace(tzinfo=UTC),
                   server_offset_min=offset, dst_rule=rule)
    assert got is fresh


def test_freshness():
    assert is_fresh(datetime(2026, 12, 9, 13, tzinfo=UTC), Timeframe.H1, NOW)
    assert not is_fresh(datetime(2026, 12, 9, 11, tzinfo=UTC), Timeframe.H1, NOW)
    assert not is_fresh(None, Timeframe.H1, NOW)


def frame(times) -> pd.DataFrame:
    idx = pd.DatetimeIndex(times, tz="UTC")
    return pd.DataFrame({"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0},
                        index=idx)


def test_quality_report_classifies_gaps():
    t = list(pd.date_range("2026-12-03 10:00", periods=10, freq="h"))   # Thursday
    t += list(pd.date_range("2026-12-03 21:00", periods=3, freq="h"))  # 1h break: 20:00
    t += list(pd.date_range("2026-12-04 08:00", periods=3, freq="h"))  # 9h hole: suspicious
    t += list(pd.date_range("2026-12-06 23:00", periods=3, freq="h"))  # weekend
    rep = quality_report(frame(t), Timeframe.H1, 0)
    kinds = [g.kind for g in rep.gaps]
    assert kinds == ["session_break", "suspicious", "weekend"]
    assert not rep.ok and rep.misaligned == 0


def test_quality_report_flags_bad_bars_and_spikes():
    df = frame(pd.date_range("2026-12-01", periods=80, freq="h"))
    df.iloc[60, df.columns.get_loc("high")] = 160.0         # 61 vs ~2 usual range: spike
    df.iloc[70, df.columns.get_loc("close")] = 150.0        # close above high: invalid
    rep = quality_report(df, Timeframe.H1, 0)
    assert rep.spikes == [df.index[60].to_pydatetime()]
    assert [p for _, p in rep.invalid_bars] == ["open/close outside high-low range"]


# ---- broker time and daylight saving ---------------------------------------------------
SUMMER = datetime(2026, 7, 15, 12, tzinfo=UTC)
WINTER = datetime(2026, 12, 15, 12, tzinfo=UTC)


def test_dst_rules():
    assert dst_active("us", SUMMER) and not dst_active("us", WINTER)
    assert dst_active("eu", SUMMER) and not dst_active("none", SUMMER)
    assert standard_offset(180, "us", SUMMER) == 120
    assert standard_offset(120, "us", WINTER) == 120
    assert standard_offset(0, "none", SUMMER) == 0
    assert offset_at(120, "us", SUMMER) == 180 and offset_at(120, "us", WINTER) == 120


@pytest.mark.parametrize("server,expected", [
    (datetime(2026, 7, 15, 0, tzinfo=UTC), datetime(2026, 7, 14, 21, tzinfo=UTC)),
    (datetime(2026, 12, 15, 0, tzinfo=UTC), datetime(2026, 12, 14, 22, tzinfo=UTC)),
])
def test_rcg_server_midnight_to_utc(server, expected):
    assert server_to_utc(server, 120, "us") == expected


def test_vector_offsets_match_scalar():
    idx = pd.date_range("2026-01-01", "2026-12-31", freq="6h", tz="UTC")
    vec = offsets_for(idx, 120, "us")
    scalar = [offset_at(120, "us", t.to_pydatetime()) for t in idx]
    assert vec.tolist() == scalar


def test_quality_alignment_with_dst():
    """RCG-style D1 bars: 21:00 UTC in US summer, 22:00 UTC in winter, all aligned."""
    times = [datetime(2026, 7, 14, 21, tzinfo=UTC), datetime(2026, 12, 14, 22, tzinfo=UTC)]
    assert quality_report(frame(times), Timeframe.D1, 120, "us").misaligned == 0
    assert quality_report(frame(times), Timeframe.D1, 120, "none").misaligned == 1


def test_adapter_converts_summer_bars_with_rule():
    fake = FakeMT5()
    stamps = [int(datetime(2026, 7, 15, 0, tzinfo=UTC).timestamp()),
              int(datetime(2026, 12, 15, 0, tzinfo=UTC).timestamp())]
    fake.copy_rates_from_pos = lambda *a: np.array(
        [(s, 1, 2, 0.5, 1.5, 10, 5, 0) for s in stamps], dtype=RATE_DTYPE)
    a = MT5Adapter(fake, "x")
    a.connect()
    times = [b.open_time for b in a.bars("US30", Timeframe.D1, 2, 120, "us")]
    assert times == [datetime(2026, 7, 14, 21, tzinfo=UTC),
                     datetime(2026, 12, 14, 22, tzinfo=UTC)]
    fixed = [b.open_time for b in a.bars("US30", Timeframe.D1, 2, 120, "none")]
    assert fixed[0] - times[0] == timedelta(hours=1)
