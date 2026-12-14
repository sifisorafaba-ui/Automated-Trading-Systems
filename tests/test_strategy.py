"""Strategy rules on hand-built scenarios with prices worked out on paper.

BUY scenario (M15 ATR 2.0, so retest tolerance 0.5 and stop buffer 0.5; spread 0.2):
  M15 BOS above 101.0, retest bar low 101.1 closes 101.6; M5 bullish engulfing closes 103.0.
  entry = 103.0 + 0.2 spread = 103.2, stop = 101.1 - 0.5 = 100.6, risk 2.6
  resistance at 115 -> limit 114.8 -> 3R target 111.0 fits.
SELL scenario = the same market mirrored around 100 (price -> 200 - price).
"""

import dataclasses
from datetime import UTC, datetime
from decimal import Decimal

import pandas as pd
import pytest

from app.analysis.interfaces import StructureEvent, TimeframeAnalysis, Zone
from app.analysis.mtf import build_view, combine_htf
from app.domain import Bias, Direction, Timeframe, ZoneType
from app.strategies.interfaces import NoTrade, SignalCandidate, SymbolContext
from app.strategies.mtf_price_action import MtfPriceActionStrategy

NOW = datetime(2026, 3, 2, 20, 5, tzinfo=UTC)
AS_OF = {Timeframe.D1: "2026-03-01 00:00", Timeframe.H4: "2026-03-02 16:00",
         Timeframe.H1: "2026-03-02 19:00", Timeframe.M15: "2026-03-02 19:45",
         Timeframe.M5: "2026-03-02 20:00"}
CTX = SymbolContext("XAUUSD", digits=2, stops_level_points=0, min_risk_reward=Decimal("2.0"))


def m15_frame() -> pd.DataFrame:
    rows = [(99.8, 100.5, 99.5, 100.0)] * 29
    rows += [(100.0, 102.2, 99.9, 102.0)]           # 29: closes above 101 -> BOS
    rows += [(102.0, 102.5, 101.8, 102.2)] * 2
    rows += [(102.2, 102.3, 101.1, 101.6)]          # 32: retest of 101, closes above
    rows += [(101.8, 102.8, 101.6, 102.5)] * 7
    idx = pd.date_range("2026-03-02 10:00", periods=40, freq="15min", tz="UTC")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)


def m5_frame(last=(102.5, 103.1, 102.4, 103.0)) -> pd.DataFrame:
    rows = [(102.4, 102.8, 102.2, 102.6)] * 29 + [last]
    idx = pd.date_range("2026-03-02 17:35", periods=30, freq="5min", tz="UTC")
    df = pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=idx)
    df["spread_points"] = 20.0
    return df


def ta(tf, bias, *, events=(), zones=(), indicators=None, patterns=(), trend=None):
    return TimeframeAnalysis(
        timeframe=tf, analyzer_version="ta-1.0", as_of=pd.Timestamp(AS_OF[tf], tz="UTC"),
        close=0.0, bias=bias, trend=trend or bias, structure="HH_HL", last_bos=None,
        last_choch=None, swings=[], events=list(events), zones=list(zones),
        indicators=indicators or {"atr14": 2.0}, patterns=list(patterns))


def mirror_df(df):
    out = df.copy()
    out["open"], out["close"] = 200 - df["open"], 200 - df["close"]
    out["high"], out["low"] = 200 - df["low"], 200 - df["high"]
    return out


def scenario(direction=Direction.BUY, *, resistance=115.0, h1_atr=5.0, m5_patterns=None,
             d1=None, m5_last=None, mode="strict", extra_m15_rows=None):
    buy = direction is Direction.BUY
    m15, m5 = m15_frame(), (m5_frame(m5_last) if m5_last else m5_frame())
    if extra_m15_rows is not None:
        m15 = extra_m15_rows(m15)
    event = StructureEvent("BOS", Direction.BUY, 101.0, m15.index[20], m15.index[29])
    zone = Zone(ZoneType.RESISTANCE, resistance, resistance, "prev_day_high", 1, m15.index[0])
    ema20, pats = 102.5, m5_patterns if m5_patterns is not None else ["bullish_engulfing"]
    bias = Bias.BULLISH
    if not buy:
        m15, m5 = mirror_df(m15), mirror_df(m5)
        event = dataclasses.replace(event, direction=Direction.SELL, level=99.0)
        zone = dataclasses.replace(zone, zone_type=ZoneType.SUPPORT, price_low=200 - resistance,
                                   price_high=200 - resistance)
        ema20, bias = 97.5, Bias.BEARISH
        pats = [p.replace("bullish", "bearish") for p in pats]
    analyses = {
        Timeframe.D1: ta(Timeframe.D1, d1 or bias),
        Timeframe.H4: ta(Timeframe.H4, bias),
        Timeframe.H1: ta(Timeframe.H1, bias, indicators={"atr14": h1_atr}, zones=[zone]),
        Timeframe.M15: ta(Timeframe.M15, bias, events=[event]),
        Timeframe.M5: ta(Timeframe.M5, bias, patterns=pats,
                         indicators={"atr14": 0.6, "ema20": ema20, "rsi14": 60.0}),
    }
    frames = {Timeframe.M15: m15, Timeframe.M5: m5}
    return build_view(analyses, frames, mode)


def run(view, **params):
    return MtfPriceActionStrategy(1, params).evaluate(view, CTX, NOW)


# ---- higher timeframes --------------------------------------------------------------------
@pytest.mark.parametrize("d1,h4,h1,mode,expected", [
    (Bias.BULLISH, Bias.BULLISH, Bias.BULLISH, "strict", Bias.BULLISH),
    (Bias.RANGING, Bias.BULLISH, Bias.BULLISH, "strict", Bias.NEUTRAL),
    (Bias.RANGING, Bias.BULLISH, Bias.BULLISH, "h4_h1", Bias.BULLISH),
    (Bias.BEARISH, Bias.BULLISH, Bias.BULLISH, "h4_h1", Bias.NEUTRAL),
    (Bias.BEARISH, Bias.BEARISH, Bias.RANGING, "h4_h1", Bias.NEUTRAL),
])
def test_htf_combination(d1, h4, h1, mode, expected):
    assert combine_htf(d1, h4, h1, mode)[0] is expected


def test_conflicting_htf_means_no_trade():
    d = run(scenario(d1=Bias.RANGING))
    assert isinstance(d, NoTrade) and (d.reason, d.stage) == ("htf_not_aligned", "htf")


def test_stale_data_means_no_trade():
    d = MtfPriceActionStrategy().evaluate(scenario(), CTX, datetime(2026, 3, 2, 21, tzinfo=UTC))
    assert isinstance(d, NoTrade) and d.reason == "stale_data"


# ---- confirmed signals ------------------------------------------------------------------
def test_buy_bos_retest_levels():
    d = run(scenario())
    assert isinstance(d, SignalCandidate) and d.rejection_reason is None
    assert (d.direction, d.setup_type) == (Direction.BUY, "bos_retest")
    assert d.entry_price == Decimal("103.2")        # close + spread (BUY fills at ask)
    assert d.stop_loss == Decimal("100.6")          # retest low 101.1 - 0.25 x ATR 2.0
    assert d.take_profit == Decimal("111.0")        # 3R fits before resistance at 115
    assert d.risk_reward == Decimal("3.0")
    assert d.setup_time == datetime(2026, 3, 2, 18, 0, tzinfo=UTC)
    assert d.trigger_bar_time == datetime(2026, 3, 2, 20, 0, tzinfo=UTC)
    assert ":rej:" not in d.signal_uid and "BUY:20260302T1800" in d.signal_uid
    inputs = d.decision_inputs
    assert inputs["setup"]["level"] == 101.0 and inputs["trigger"]["patterns"]
    assert "d1_h4_h1_agree" in inputs["confirmations"] and d.score == len(inputs["confirmations"])


def test_sell_is_the_exact_mirror_with_spread_on_the_stop():
    d = run(scenario(Direction.SELL))
    assert isinstance(d, SignalCandidate) and d.rejection_reason is None
    assert d.direction is Direction.SELL
    assert d.entry_price == Decimal("97.0")         # SELL fills at the bid: no spread
    assert d.stop_loss == Decimal("99.6")           # 98.9 + 0.5 buffer + 0.2 spread
    assert d.take_profit == Decimal("89.2")         # 3R below entry
    assert d.stop_loss > d.entry_price > d.take_profit


def test_falls_back_to_2r_when_3r_is_blocked():
    d = run(scenario(resistance=110.0))             # limit 109.8: 3R 111 no, 2R 108.4 yes
    assert isinstance(d, SignalCandidate) and d.rejection_reason is None
    assert d.risk_reward == Decimal("2.0") and d.take_profit == Decimal("108.4")


# ---- rejected signals --------------------------------------------------------------------
def test_target_blocked_is_rejected():
    d = run(scenario(resistance=107.0))             # limit 106.8 < 2R 108.4
    assert isinstance(d, SignalCandidate)
    assert d.rejection_reason.startswith("target_blocked") and d.take_profit is None
    assert ":rej:20260302T2000" in d.signal_uid


def test_minor_m15_zone_does_not_cap_the_target():
    view = scenario()
    a = dict(view.by_timeframe)
    minor = Zone(ZoneType.RESISTANCE, 104.0, 104.3, "swing", 1, view.frames[Timeframe.M15].index[0])
    a[Timeframe.M15] = dataclasses.replace(a[Timeframe.M15], zones=[minor])
    d = run(build_view(a, view.frames))
    assert d.rejection_reason is None and d.risk_reward == Decimal("3.0")
    # ...but the same zone on H1 does.
    a[Timeframe.H1] = dataclasses.replace(a[Timeframe.H1], zones=[minor])
    assert run(build_view(a, view.frames)).rejection_reason.startswith("target_blocked")


def test_stop_too_wide_is_rejected():
    d = run(scenario(h1_atr=1.0))                   # risk 2.6 > 2 x H1 ATR 1.0
    assert isinstance(d, SignalCandidate) and d.rejection_reason.startswith("stop_too_wide")


def test_no_target_meeting_min_rr_is_rejected():
    d = run(scenario(), risk_reward_targets=[1.5])            # below the 2.0 minimum
    assert isinstance(d, SignalCandidate) and d.rejection_reason.startswith("no_target")


def test_broker_minimum_stop_widens_the_stop():
    ctx = dataclasses.replace(CTX, stops_level_points=500)        # 5.00 minimum
    d = MtfPriceActionStrategy().evaluate(scenario(), ctx, NOW)
    assert d.stop_loss == Decimal("98.2")           # 103.2 - 5.0
    assert "stop widened" in d.decision_inputs["levels"]["notes"][0]


# ---- waiting / no setup ------------------------------------------------------------------
def test_no_m5_confirmation_waits():
    d = run(scenario(m5_patterns=[]))
    assert isinstance(d, NoTrade) and d.reason == "waiting_for_m5_trigger"


def test_m5_close_below_ema20_waits():
    d = run(scenario(m5_last=(102.5, 102.6, 102.0, 102.1)))       # close below EMA20 102.5
    assert isinstance(d, NoTrade) and d.reason == "waiting_for_m5_trigger"
    assert run(scenario(m5_last=(102.5, 102.6, 102.0, 102.1)), require_m5_ema20=False) \
        .direction is Direction.BUY


def test_failed_breakout_voids_the_setup():
    def fail(m15):
        m15.iloc[35] = (101.0, 101.2, 100.0, 100.2)   # closes below 101 - 0.5 tolerance
        return m15
    d = run(scenario(extra_m15_rows=fail))
    assert isinstance(d, NoTrade) and d.reason == "no_m15_setup"


def test_old_break_outside_lookback_is_ignored():
    d = run(scenario(), setup_lookback_m15=4)        # BOS at bar 29 is older than 4 bars
    assert isinstance(d, NoTrade) and d.reason == "no_m15_setup"


def test_zone_rejection_setup():
    view = scenario()
    m15 = view.frames[Timeframe.M15].copy()
    m15.iloc[36] = (100.8, 101.0, 99.2, 100.9)       # pin bar into support 99.5-100.2
    m15.iloc[37:] = (100.9, 101.5, 100.7, 101.3)
    support = Zone(ZoneType.SUPPORT, 99.5, 100.2, "swing", 3, m15.index[0])
    a = dict(view.by_timeframe)
    a[Timeframe.M15] = dataclasses.replace(a[Timeframe.M15], events=[],
                                           zones=a[Timeframe.M15].zones + [support])
    a[Timeframe.M5] = dataclasses.replace(a[Timeframe.M5],
                                          indicators={"atr14": 0.6, "ema20": 101.0})
    m5 = m5_frame(last=(101.2, 101.9, 101.1, 101.8))
    d = run(build_view(a, {Timeframe.M15: m15, Timeframe.M5: m5}))
    assert isinstance(d, SignalCandidate) and d.setup_type == "zone_rejection"
    assert d.decision_inputs["setup"]["zone"]["strength"] == 3
    assert d.stop_loss == Decimal("98.7")            # pin low 99.2 - 0.5 buffer
    assert "zone_tested_2plus" in d.decision_inputs["confirmations"]


def test_same_inputs_same_decision():
    assert run(scenario()) == run(scenario())
