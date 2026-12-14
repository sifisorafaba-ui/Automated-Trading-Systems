"""Backtester: fill model, costs, risk rules and statistics on hand-built price paths.

Instrument used throughout: digits 2, tick 0.01 worth 1.00 -> 100 per 1.0 move per lot;
spread 20 points = 0.20; entry slippage 0.5 spread = 0.10; stop slippage 1 spread = 0.20.
"""

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from app.backtest import metrics
from app.backtest.signals import LazyAnalyses, SignalRecord, generate
from app.backtest.simulator import (
    Costs,
    Management,
    RiskRules,
    SymbolSpec,
    TradeResult,
    simulate,
)

T0 = pd.Timestamp("2026-03-03 10:00", tz="UTC")       # a Tuesday
SPEC = SymbolSpec("XAUUSD", "XAUUSD", 2, 0.01, 1.0, 100.0, 0.01, 0.01, 100.0)


def bars(rows, start=T0, sym_spread=20):
    idx = pd.date_range(start, periods=len(rows), freq="5min")
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)
    df["spread_points"] = sym_spread
    return df


def sig(direction="BUY", stop=99.0, target=104.0, at=T0, symbol="XAUUSD", setup="bos_retest"):
    return SignalRecord("v", symbol, f"{symbol}-{at}-{direction}", direction, setup,
                        at.isoformat(), 100.0, stop, target, 2.0, 3.0, None)


def run(signals, df, equity=100_000.0, specs=None, **kw):
    specs = specs or {"XAUUSD": SPEC}
    data = df if isinstance(df, dict) else {"XAUUSD": df}
    return simulate(signals, data, specs, equity, **kw)


FLAT = (100.0, 100.5, 99.8, 100.2)


# ---- fills and exits --------------------------------------------------------------------
def test_buy_fill_includes_spread_and_slippage_and_stop_exit():
    df = bars([FLAT, (100.0, 100.3, 99.9, 100.1), (100.0, 100.1, 98.5, 98.8)])
    r = run([sig()], df)
    t = r.trades[0]
    assert t.entry == pytest.approx(100.30)          # open 100 + spread 0.20 + slip 0.10
    assert (t.reason, t.exit) == ("stop_loss", pytest.approx(98.80))   # stop 99 - 0.20
    # risk sized on (100.30 - 99.00 + 0.20) = 1.50 per unit -> 1000 / 150 = 6.66 lots
    assert t.volume == pytest.approx(6.66)
    assert t.r == pytest.approx(-1.0, abs=0.01)


def test_take_profit():
    df = bars([FLAT, FLAT, (100.4, 104.5, 100.3, 104.2)])
    t = run([sig()], df).trades[0]
    assert t.reason == "take_profit" and t.exit == 104.0 and t.r > 2.4


def test_gap_through_stop_fills_at_the_open():
    df = bars([FLAT, FLAT, (97.0, 97.5, 96.8, 97.2)])
    t = run([sig()], df).trades[0]
    assert t.reason == "stop_gap" and t.exit == pytest.approx(96.80) and t.r < -2


def test_bar_touching_stop_and_target_counts_as_a_loss():
    df = bars([FLAT, FLAT, (100.3, 104.5, 98.5, 101.0)])
    assert run([sig()], df).trades[0].reason == "stop_loss"


def test_sell_exits_on_the_ask():
    df = bars([FLAT, FLAT, (100.6, 100.9, 100.5, 100.8)])          # ask high 101.1
    s = sig("SELL", stop=101.0, target=96.0)
    t = run([s], df).trades[0]
    assert t.entry == pytest.approx(99.90)           # bid 100 - slip 0.10
    assert t.reason == "stop_loss" and t.exit == pytest.approx(101.20)


def test_no_fill_when_the_next_bar_is_missing():
    df = bars([FLAT])                                 # nothing after the signal bar
    r = run([sig()], df)
    assert not r.trades and r.rejected["no_fill_market_closed"] == 1


def test_price_already_past_target_is_skipped():
    df = bars([FLAT, (104.5, 105, 104, 104.8), FLAT])
    r = run([sig()], df)
    assert not r.trades and r.rejected["price_moved_past_levels"] == 1


def test_live_rr_rechecked_at_fill():
    df = bars([FLAT, (101.9, 102, 101.8, 101.9), FLAT])   # entry 102.2: (104-102.2)/3.2 < 2
    assert run([sig()], df).rejected["live_rr_below_min"] == 1


# ---- risk rules ---------------------------------------------------------------------------
def test_one_position_per_instrument():
    df = bars([FLAT] * 6)
    r = run([sig(at=T0), sig(at=T0 + timedelta(minutes=10))], df)
    assert len(r.trades) == 1 and r.rejected["one_per_instrument"] == 1


def test_three_losses_lock_the_rest_of_the_day():
    rows, sigs = [], []
    for i in range(4):                                  # 4 setups, each stopped out
        sigs.append(sig(at=T0 + timedelta(minutes=15 * i)))
        rows += [FLAT, FLAT, (100.0, 100.1, 98.5, 98.8)]
    r = run(sigs, bars(rows))
    assert len(r.trades) == 3 and r.rejected["consecutive_losses_lockout"] == 1


def test_daily_loss_limit():
    rules = RiskRules(risk_pct=2.0, max_daily_loss_pct=3.0, max_consecutive_losses=99,
                      max_open_risk_pct=5, max_correlated_pct=5)
    rows, sigs = [], []
    for i in range(3):
        sigs.append(sig(at=T0 + timedelta(minutes=15 * i)))
        rows += [FLAT, FLAT, (100.0, 100.1, 98.5, 98.8)]
    r = run(sigs, bars(rows), rules=rules)
    assert len(r.trades) == 2 and r.rejected["daily_loss_limit"] == 1


def test_correlated_indices_capped():
    us30 = SymbolSpec("US30", "US30", 2, 0.01, 1.0, 100.0, 0.01, 0.01, 100.0)
    nas = SymbolSpec("NAS100", "NAS100", 2, 0.01, 1.0, 100.0, 0.01, 0.01, 100.0)
    df = bars([FLAT] * 5)
    r = run([sig(symbol="US30"), sig(symbol="NAS100")], {"US30": df, "NAS100": df},
            specs={"US30": us30, "NAS100": nas})
    assert len(r.trades) == 1 and r.rejected["correlated_risk"] == 1


def test_minimum_volume_over_budget():
    big = SymbolSpec("XAUUSD", "XAUUSD", 2, 0.01, 1.0, 100.0, 10.0, 0.01, 100.0)  # min 10 lots
    r = run([sig()], bars([FLAT] * 3), specs={"XAUUSD": big})
    assert r.rejected["min_volume_over_budget"] == 1


def test_commission_reduces_net():
    df = bars([FLAT, FLAT, (100.4, 104.5, 100.3, 104.2)])
    a = run([sig()], df).trades[0]
    b = run([sig()], df, costs=Costs(commission_per_lot=7.0)).trades[0]
    assert b.commission == pytest.approx(7.0 * b.volume) and b.net < a.net


# ---- swap and management ------------------------------------------------------------------
def test_swap_charged_per_weekday_rollover_triple_on_wednesday():
    spec = SymbolSpec("XAUUSD", "XAUUSD", 2, 0.01, 1.0, 100.0, 0.01, 0.01, 100.0,
                      swap_mode=4, swap_long=-5.0, rollover3=2)
    start = pd.Timestamp("2026-03-03 23:45", tz="UTC")             # Tuesday night
    idx = pd.date_range(start, periods=12 * 24 * 2 // 1, freq="5min")  # into Thursday night
    df = pd.DataFrame({"open": 100.0, "high": 100.5, "low": 99.8, "close": 100.2,
                       "spread_points": 20}, index=idx)
    r = run([sig(at=start)], {"XAUUSD": df}, specs={"XAUUSD": spec})
    t = r.trades[0]
    # rollovers: Wed 00:00 (Tuesday's, x1) and Thu 00:00 (Wednesday's, x3) = 4 nights
    assert t.swap == pytest.approx(-5.0 * 4 * t.volume, rel=1e-6)


def test_break_even_moves_stop_after_one_r():
    rows = [FLAT, FLAT, (100.4, 102.0, 100.3, 101.8), (101.0, 101.1, 100.0, 100.2)]
    r = run([sig()], bars(rows), mgmt=Management(break_even=True))
    t = r.trades[0]
    assert t.reason == "stop_loss" and t.exit == pytest.approx(100.30 - 0.20)


# ---- statistics ----------------------------------------------------------------------------
def _t(r):
    return TradeResult("v", "X", "X", "BUY", "s", "", "", "", 0, 0, 0, 0, 1, "x", r * 100, 0, 0,
                       r * 100, 100, r, 60)


def test_stats_and_verdicts():
    s = metrics.stats([_t(2), _t(-1), _t(-1), _t(2)])
    assert s["win_rate"] == 0.5 and s["expectancy_r"] == 0.5 and s["profit_factor"] == 2.0
    assert "far too few" in metrics.verdict(s)
    lose = metrics.stats([_t(-1)] * 30 + [_t(1)] * 10)
    assert "loses money" in metrics.verdict(lose)
    noise = metrics.stats([_t(2.2), _t(-1)] * 20)
    assert metrics.verdict(noise)
    eq = pd.Series([100, 120, 90, 130], index=pd.date_range(T0, periods=4, freq="1D"))
    assert metrics.max_drawdown_pct(eq) == pytest.approx(25.0)


# ---- Stage A -------------------------------------------------------------------------------
def _frames(n_m5=900, seed=3):
    rng = np.random.default_rng(seed)
    out = {}
    from app.domain import Timeframe
    for tf, n, step in ((Timeframe.D1, 120, "1D"), (Timeframe.H4, 300, "4h"),
                        (Timeframe.H1, 400, "1h"), (Timeframe.M15, 600, "15min"),
                        (Timeframe.M5, n_m5, "5min")):
        end = T0 + pd.Timedelta(days=3)
        idx = pd.date_range(end=end.floor(step), periods=n, freq=step)
        c = 2000 + np.cumsum(rng.normal(0, 2, n))
        o = np.r_[c[0], c[:-1]]
        out[tf] = pd.DataFrame({"open": o, "high": np.maximum(o, c) + 1,
                                "low": np.minimum(o, c) - 1, "close": c,
                                "tick_volume": 1.0, "spread_points": 20.0}, index=idx)
    return out


class CountingEngine:
    def __init__(self):
        from app.analysis.engine import TechnicalAnalysisEngine
        self.inner, self.calls = TechnicalAnalysisEngine(), []
        self.p, self.version = self.inner.p, self.inner.version

    def analyze(self, df, tf, *a):
        self.calls.append(tf)
        return self.inner.analyze(df, tf, *a)


def test_lazy_analyses_only_compute_what_is_asked():
    from app.domain import Timeframe
    eng = CountingEngine()
    f = _frames()
    lazy = LazyAnalyses(f, eng, 0, "none", {})
    _ = lazy[Timeframe.D1], lazy[Timeframe.D1]
    assert eng.calls == [Timeframe.D1]


def test_stage_a_no_look_ahead_and_cache(tmp_path, monkeypatch):
    from app.backtest import signals as sigmod
    from app.domain import Timeframe
    from app.strategies.interfaces import SymbolContext
    monkeypatch.setattr(sigmod, "CACHE_DIR", tmp_path)
    full = _frames()
    m5 = full[Timeframe.M5]
    ctx = SymbolContext("XAUUSD", 2)
    variants = {"a": {"require_fresh_data": False}, "b": {"require_fresh_data": False,
                                                          "htf_alignment": "h4_h1"}}
    start, end = m5.index[-150], m5.index[-1]
    eng = CountingEngine()
    s_full, why = generate(full, ctx, variants, start, end, 0, "none", eng)
    assert sum(why["a"].values()) == 149                     # every step accounted for
    calls = len(eng.calls)
    s_again, _ = generate(full, ctx, variants, start, end, 0, "none", eng)
    assert len(eng.calls) == calls and s_again == s_full    # served from cache
    # Truncating the data after `cut` must not change anything decided before `cut`.
    cut = m5.index[-60]
    trimmed = {tf: df[df.index < cut + pd.Timedelta(minutes=5)] for tf, df in full.items()}
    s_trim, _ = generate(trimmed, ctx, variants, start, cut + pd.Timedelta(minutes=5), 0,
                         "none", CountingEngine(), use_cache=False)
    before = [s for s in s_full if pd.Timestamp(s.signal_time) <= cut]
    assert s_trim == before
    assert datetime.now(UTC)


def test_zero_tick_value_derived_from_usd_siblings():
    from types import SimpleNamespace as NS

    from app.backtest.run import spec_from
    usd = {"currency_profit": "USD"}
    gold = NS(symbol="XAUUSD", digits=2, tick_size=0.001, tick_value=0, contract_size=100,
              volume_min=0.01, volume_step=0.01, volume_max=100, raw_spec=usd)
    us30 = NS(symbol="US30", digits=2, tick_size=0.01, tick_value=17.5908, contract_size=100,
              volume_min=0.01, volume_step=0.01, volume_max=100, raw_spec=usd)
    spec = spec_from(gold, "XAUUSD", [gold, us30], warn=lambda *_: None)
    assert spec.tick_value == pytest.approx(1.75908)
    with pytest.raises(ValueError):
        spec_from(gold, "XAUUSD", [gold], warn=lambda *_: None)
