"""Early entry (redesign Phase 4): rules, parity with the strict formulas and the M1 backtest."""

import dataclasses
from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from app.backtest import intrabar as ib
from app.backtest.signals import SignalRecord
from app.domain import Direction, Timeframe
from app.strategies import early_entry as ee
from app.strategies.interfaces import NoTrade, SignalCandidate
from app.strategies.mtf_price_action import MtfPriceActionStrategy
from tests.test_strategy import CTX, NOW, scenario

STRICT = MtfPriceActionStrategy()
T0 = pd.Timestamp("2026-03-03 10:00", tz="UTC")
F = ib.Fills(point=0.01)                                    # spread 20 points = 0.20


def opp(**kw) -> ee.Opportunity:
    """BUY, level 100, invalid below 99.5, last M5 high 101, ATR(M15) 2: break at 101.1."""
    base = {"key": "X:BUY:bos_retest:20260303T0930", "direction": "BUY",
            "setup_type": "bos_retest", "setup_time": str(T0), "as_of": T0.isoformat(),
            "extreme": 99.8, "invalid_level": 99.5, "level": 100.0, "atr_m15": 2.0,
            "atr_h1": 5.0, "m5_high": 101.0, "m5_ema20": 100.5, "obstacles": (), "min_risk": 1.0,
            "max_risk": 10.0, "stop_buffer": 0.5, "obstacle_buffer": 0.2, "targets": (3.0, 2.0)}
    return ee.Opportunity(**{**base, **kw})


def m1(rows, start=T0, spread=20.0) -> ib.M1:
    idx = pd.date_range(start, periods=len(rows), freq="1min")
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx, dtype=float)
    df["spread_points"] = spread
    return ib.M1(df)


FLAT = (100.6, 100.8, 100.55, 100.7)                        # no touch of 100 +/- 0.5, no break
BREAK = (100.7, 101.4, 100.6, 101.3)


def fired(trades):
    return sorted(t.variant for t in trades)


# ---- preparation ------------------------------------------------------------------------
@pytest.mark.parametrize("direction", [Direction.BUY, Direction.SELL])
def test_prepared_while_the_strict_strategy_still_waits(direction):
    view = scenario(direction, m5_patterns=[])
    d = STRICT.evaluate(view, CTX, NOW)
    assert isinstance(d, NoTrade) and d.reason == "waiting_for_m5_trigger"
    o = ee.prepare(view, CTX, NOW, STRICT)
    assert isinstance(o, ee.Opportunity) and o.direction == direction.value
    assert o.setup_type == "bos_retest" and o.level == pytest.approx(101.0 if o.buy else -99.0)


def test_nothing_is_prepared_when_the_strict_checks_fail():
    late = datetime(2026, 3, 2, 21, tzinfo=UTC)
    assert ee.prepare(scenario(), CTX, late, STRICT).reason == "stale_data"
    from app.domain import Bias
    assert ee.prepare(scenario(d1=Bias.RANGING), CTX, NOW, STRICT).reason == "htf_not_aligned"


@pytest.mark.parametrize("direction", [Direction.BUY, Direction.SELL])
@pytest.mark.parametrize("resistance", [115.0, 109.5])
def test_levels_match_the_strict_strategy_for_the_same_entry(direction, resistance):
    view = scenario(direction, resistance=resistance)
    d = STRICT.evaluate(view, CTX, NOW)
    o = ee.prepare(view, CTX, NOW, STRICT)
    assert isinstance(d, SignalCandidate)
    sign = 1 if o.buy else -1
    lv = ee.levels(o, sign * float(d.entry_price), np.inf, d.decision_inputs["levels"]["spread"])
    assert sign * lv.stop == pytest.approx(float(d.stop_loss), abs=0.006)
    if d.take_profit is None:
        assert lv.rejection == "target_blocked"
    else:
        assert sign * lv.target == pytest.approx(float(d.take_profit), abs=0.02)
        assert lv.rr == float(d.risk_reward)


def test_strict_and_early_share_one_opportunity_key():
    view = scenario()
    d, o = STRICT.evaluate(view, CTX, NOW), ee.prepare(view, CTX, NOW, STRICT)
    assert o.key == ee.opportunity_key(CTX.symbol, d.direction.value, d.setup_type, d.setup_time)


# ---- triggers ---------------------------------------------------------------------------
def test_level_break_fills_at_the_trigger_price_plus_costs():
    trades, _ = ib.entries([opp()], m1([FLAT, FLAT, BREAK, FLAT, FLAT, FLAT]), F)
    t = next(t for t in trades if t.variant == "level_break")
    assert fired(trades) == ["level_break", "level_break_ema"]
    assert t.entry_i == 2 and t.entry == pytest.approx(101.1 + 0.2 + 0.1)   # spread, slippage
    assert t.stop == pytest.approx(99.8 - 0.5)
    assert t.target == pytest.approx(t.entry + 3 * (t.entry - t.stop))


def test_level_break_after_a_gap_fills_at_the_open():
    gap = (102.0, 102.5, 101.9, 102.2)
    trades, _ = ib.entries([opp()], m1([FLAT, gap, FLAT, FLAT, FLAT, FLAT]), F)
    assert trades[0].entry == pytest.approx(102.0 + 0.3)


def test_the_ema_filter_only_blocks_its_own_variant():
    trades, counts = ib.entries([opp(m5_ema20=105.0)], m1([FLAT, BREAK] + [FLAT] * 4), F)
    assert fired(trades) == ["level_break"] and counts["level_break_ema"]["ema"] == 1


def test_momentum_and_reclaim_fill_at_the_next_open():
    quiet = [(100.6, 100.7, 100.55, 100.6)] * 20
    start = T0 - pd.Timedelta(minutes=20)
    strong = (100.6, 102.0, 100.55, 101.95)
    trades, _ = ib.entries([opp()], m1([*quiet, strong, (102.1, 102.2, 102.0, 102.1), *quiet],
                                       start), F, {"momentum": ("momentum", False)})
    assert [t.entry_i for t in trades] == [21] and trades[0].entry == pytest.approx(102.4)
    dip = (100.6, 100.7, 99.9, 100.6)                        # touches 100, closes at the top
    trades, _ = ib.entries([opp()], m1([FLAT, dip, FLAT, FLAT, FLAT, FLAT]), F,
                           {"reclaim": ("reclaim", False)})
    assert [t.entry_i for t in trades] == [2] and trades[0].entry == pytest.approx(100.9)


def test_reclaim_needs_a_touch_first():
    trades, _ = ib.entries([opp()], m1([(100.6, 100.8, 100.55, 100.8)] * 6), F,
                           {"reclaim": ("reclaim", False)})
    assert trades == []


def test_one_entry_per_opportunity_even_over_several_m5_bars():
    later = opp(as_of=(T0 + pd.Timedelta(minutes=5)).isoformat())
    trades, _ = ib.entries([opp(), later], m1([FLAT, BREAK, FLAT, BREAK, FLAT] * 3), F)
    assert fired(trades) == ["level_break", "level_break_ema"]


def test_a_close_beyond_the_invalidation_level_ends_it_for_good():
    bad = (100.0, 100.1, 99.2, 99.4)
    later = opp(as_of=(T0 + pd.Timedelta(minutes=5)).isoformat())
    trades, _ = ib.entries([opp(), later], m1([FLAT, bad] + [BREAK] * 10), F)
    assert trades == []


@pytest.mark.parametrize("between,minutes", [([None], 10), ([], 60)])
def test_an_interrupted_or_closed_market_ends_it_for_good(between, minutes):
    later = opp(as_of=(T0 + pd.Timedelta(minutes=minutes)).isoformat())
    bars = m1([FLAT] * 9 + [BREAK] * 70)
    assert ib.entries([opp(), *between, later], bars, F)[0] == []
    assert ib.entries([later], bars, F)[0]                   # on its own it would have traded


def test_too_little_room_or_too_wide_a_stop_is_refused():
    bars = m1([FLAT, BREAK] + [FLAT] * 4)
    assert ib.entries([opp(obstacles=(103.0,))], bars, F)[1]["level_break"] == {
        "target_blocked": 1}
    assert ib.entries([opp(max_risk=1.0)], bars, F)[1]["level_break"] == {"stop_too_wide": 1}


def mirror_bars(rows, spread):
    """Bid bars whose SELL is the exact mirror (around 200) of the BUY in `rows`."""
    return [(200 - o, 200 - lo, 200 - h, 200 - c) for o, h, lo, c in rows]


def test_sell_mirrors_buy_without_costs():
    free = ib.Fills(point=0.01, entry_slip_spreads=0, stop_slip_spreads=0)
    rows = [FLAT, (100.6, 100.7, 99.9, 100.6), BREAK, FLAT, FLAT, (101, 112, 101, 111.0)]
    flip = {k: v - 200 for k, v in {"extreme": 99.8, "invalid_level": 99.5, "level": 100.0,
                                    "m5_high": 101.0, "m5_ema20": 100.5}.items()}
    sell = opp(key="X:SELL", direction="SELL", **flip)
    b_bars, s_bars = m1(rows, spread=0), m1(mirror_bars(rows, 0), spread=0)
    b = [ib.outcome(t, b_bars, free) for t in ib.entries([opp()], b_bars, free)[0]]
    s = [ib.outcome(t, s_bars, free) for t in ib.entries([sell], s_bars, free)[0]]
    assert fired(b) == fired(s) and len(b) >= 4
    for x, y in zip(b, s, strict=True):
        assert x.entry + y.entry == pytest.approx(200) and x.stop + y.stop == pytest.approx(200)
        assert (x.entry_i, x.exit_i, x.reason) == (y.entry_i, y.exit_i, y.reason)
        assert x.r == pytest.approx(y.r)


def test_no_look_ahead():
    """Changing anything after minute k never changes an entry filled at or before k."""
    rng = np.random.default_rng(3)
    n = 600
    c = 100.5 + np.cumsum(rng.normal(0, 0.12, n))
    o = np.r_[c[0], c[:-1]]
    rows = np.c_[o, np.maximum(o, c) + 0.05, np.minimum(o, c) - 0.05, c]
    opps = [opp(key=f"k{i // 6}", as_of=(T0 + pd.Timedelta(minutes=5 * i)).isoformat(),
                m5_high=float(rows[max(0, 5 * i - 5):5 * i + 1, 1].max()),
                level=float(c[max(0, 5 * i - 20)]), invalid_level=float(c[5 * i]) - 2,
                extreme=float(c[5 * i]) - 1, m5_ema20=float(c[5 * i]) - 0.2)
            for i in range(n // 5)]
    full, _ = ib.entries(opps, m1(rows), F)
    assert len(full) > 30 and {t.variant for t in full} == set(ee.VARIANTS)
    for k in (97, 250, 431):
        other = rows.copy()
        other[k + 1:] = other[k + 1:] * 0.5 + 80
        cut, _ = ib.entries([x for x in opps if pd.Timestamp(x.as_of) <= T0 + pd.Timedelta(
            minutes=k)], m1(other), F)

        def early(ts, k=k):
            return [dataclasses.astuple(t) for t in ts if t.entry_i <= k and not (
                t.entry_i == k and t.variant.startswith("level"))]
        assert early(cut) == early(full)


# ---- outcomes ---------------------------------------------------------------------------
def trade(direction="BUY", entry=100.0, stop=99.0, target=103.0, i=0):
    return ib.Trade("v", "k", direction, "s", i, "", entry, stop, target, 3.0)


def test_stop_counts_first_and_slips():
    t = ib.outcome(trade(), m1([(100, 104, 98.5, 103.5)]), F)
    assert t.reason == "stop" and t.exit == pytest.approx(98.8) and t.r == pytest.approx(-1.0)


def test_target_and_gaps():
    assert ib.outcome(trade(), m1([FLAT, (101, 103.2, 101, 103)]), F).r == pytest.approx(3 / 1.2)
    t = ib.outcome(trade(), m1([FLAT, (97, 97.5, 96.5, 97)]), F)
    assert t.exit == pytest.approx(96.8) and t.r < -2.5       # worse than the stop


def test_a_sell_exits_on_the_ask():
    t = trade("SELL", 100.0, 101.0, 97.0)
    assert ib.outcome(t, m1([(100, 100.85, 99.9, 100)]), F).reason == "stop"
    t = trade("SELL", 100.0, 101.0, 97.0)
    r = ib.outcome(t, m1([(100, 100.1, 96.9, 97), (97, 97, 96.7, 96.8)]), F)
    assert r.reason == "target" and r.exit_i == 1             # bid 96.9 is ask 97.1: not yet


def test_swap_is_charged_per_night_and_triple_once_a_week():
    f = ib.Fills(point=0.01, swap_long_points=-10, rollover3=2)
    day = pd.Timestamp("2026-03-03 12:00", tz="UTC").value    # Tuesday
    n = 24 * 60 * ib.M1_NS
    assert ib._swap_price(True, day, day + n, f) == pytest.approx(-0.1)
    assert ib._swap_price(True, day, day + 2 * n, f) == pytest.approx(-0.4)
    # Tue 1, Wed 3, Thu 1, Fri 1, nothing at the weekend
    assert ib._swap_price(True, day, day + 6 * n, f) == pytest.approx(-0.6)
    assert ib._swap_price(False, day, day + n, f) == 0


def test_overlapping_trades_are_dropped():
    a, b, c = trade(i=0), trade(i=5), trade(i=20)
    a.exit_i, b.exit_i, c.exit_i = 10, 12, 30
    assert ib.one_at_a_time([c, b, a]) == [a, c]


def test_strict_signals_fill_at_the_first_m1_open_after_the_close():
    sig = SignalRecord("baseline", "X", "mtf_price_action:v1:X:BUY:20260303T0930", "BUY",
                       "bos_retest", (T0 - pd.Timedelta(minutes=5)).isoformat(), 100.0, 99.0,
                       103.5, 3.0, 1.0, None)
    t = ib.strict_trades([sig], m1([(100.2, 101, 100, 100.5)] * 3), F, "baseline")
    assert len(t) == 1 and t[0].entry_i == 0 and t[0].entry == pytest.approx(100.5)
    assert t[0].key == opp().key
    late = m1([(100.2, 101, 100, 100.5)] * 3, T0 + pd.Timedelta(minutes=30))
    assert ib.strict_trades([sig], late, F, "baseline") == []


def test_contexts_use_only_completed_bars():
    from app.analysis.engine import TechnicalAnalysisEngine
    end, full = pd.Timestamp("2026-03-06 12:00", tz="UTC"), {}
    # One rising, oscillating M5 path; the other timeframes are built from it.
    idx = pd.date_range(end=end, periods=90 * 288, freq="5min", inclusive="left")
    n = len(idx)
    x = np.arange(n)
    rng = np.random.default_rng(5)
    c = 2000 + 0.02 * x + 60 * np.sin(x / 1500) + 12 * np.sin(x / 110) \
        + np.cumsum(rng.normal(0, 0.4, n))
    o = np.r_[c[0], c[:-1]]
    m5f = pd.DataFrame({"open": o, "high": np.maximum(o, c) + 0.6,
                        "low": np.minimum(o, c) - 0.6, "close": c, "tick_volume": 1.0,
                        "spread_points": 20.0}, index=idx)
    how = {"open": "first", "high": "max", "low": "min", "close": "last", "tick_volume": "sum",
           "spread_points": "last"}
    full[Timeframe.M5] = m5f
    for tf, step in ((Timeframe.M15, "15min"), (Timeframe.H1, "1h"), (Timeframe.H4, "4h"),
                     (Timeframe.D1, "1D")):
        full[tf] = m5f.resample(step).agg(how)
    loose = MtfPriceActionStrategy(1, {"require_fresh_data": False, "htf_alignment": "h4_h1"})
    m5 = full[Timeframe.M5].index
    start, cut = m5[-1500], m5[-300]

    def run(data):
        return ib.contexts(data, CTX, start, cut, 0, "none", TechnicalAnalysisEngine(), loose)
    a = run(full)
    b = run({tf: df[df.index < cut] for tf, df in full.items()})
    assert a == b and sum(x is not None for x in a) > 10
