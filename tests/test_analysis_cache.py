"""Redesign Phase 2: reused analysis must be indistinguishable from a full recomputation."""

import json
from datetime import timedelta

import pandas as pd
import pytest
from sqlalchemy import delete, func, select

from app.analysis import engine as engine_mod
from app.analysis.cache import AnalysisCache
from app.analysis.engine import VERSION, TechnicalAnalysisEngine
from app.analysis.service import ANALYSIS_BARS, analyze_if_stale, engine_from_db, snapshot
from app.core.config import Settings
from app.domain import BrokerCode, Timeframe
from app.models import BrokerSymbol, Candle, MarketAnalysis, StrategySetting
from app.strategies import service as signals
from tests.test_signals import setup_world
from tests.test_worker import exness, make_worker

HTF = (Timeframe.D1, Timeframe.H4, Timeframe.H1, Timeframe.M15)


def dump(x) -> str:
    return json.dumps(snapshot(x), sort_keys=True, default=str)


def same(a, b) -> None:
    assert dump(a.decision) == dump(b.decision)
    assert a.view.htf_bias == b.view.htf_bias and a.view.reason == b.view.reason
    for tf in Timeframe:
        assert dump(a.view.by_timeframe[tf]) == dump(b.view.by_timeframe[tf]), tf
        pd.testing.assert_frame_equal(a.view.frames[tf], b.view.frames[tf])


def add_bar(db, bs, tf=Timeframe.M5, bars=1, close=2655.0):
    last = db.scalar(select(func.max(Candle.open_time)).where(
        Candle.broker_symbol_id == bs.id, Candle.timeframe == tf))
    db.add(Candle(broker_symbol_id=bs.id, timeframe=tf,
                  open_time=last + bars * timedelta(minutes=5), open=2650, high=2660, low=2640,
                  close=close, tick_volume=5, spread_points=20))
    db.commit()


@pytest.fixture()
def world(db):
    fake, acc, bs = setup_world(db)
    return db, fake, acc, bs, AnalysisCache(ANALYSIS_BARS)


def get(world, tf=Timeframe.M5, engine=None, offset=0, rule="none"):
    db, _, _, bs, cache = world
    return cache.get(db, bs.id, tf, engine or engine_from_db(db), offset, rule)


def test_cached_evaluation_equals_full_evaluation_as_bars_arrive(world):
    db, fake, acc, bs, cache = world
    for i in range(6):
        for _ in range(2):           # second pass is served from the cache
            same(signals.evaluate(db, bs, acc, fake.now, cache),
                 signals.evaluate(db, bs, acc, fake.now))
        fake.now += timedelta(minutes=5)
        add_bar(db, bs, close=2641.0 + 3 * i)


def test_only_the_changed_timeframe_is_recomputed(world):
    db, fake, acc, bs, cache = world
    signals.evaluate(db, bs, acc, fake.now, cache)
    assert cache.recomputed == {tf.value: 1 for tf in Timeframe}
    signals.evaluate(db, bs, acc, fake.now, cache)
    assert cache.hits == 5
    add_bar(db, bs)
    signals.evaluate(db, bs, acc, fake.now, cache)
    assert cache.recomputed == {"M5": 2, **{tf.value: 1 for tf in HTF}}


def test_filled_gap_and_deleted_bar_invalidate_although_the_last_bar_is_the_same(world):
    db, _, _, bs, cache = world
    add_bar(db, bs, bars=2)                       # leaves a one-bar gap
    before, _ = get(world)
    filler = before.index[-1].to_pydatetime() - timedelta(minutes=5)
    db.add(Candle(broker_symbol_id=bs.id, timeframe=Timeframe.M5, open_time=filler, open=1,
                  high=2, low=1, close=2, tick_volume=1, spread_points=1))
    db.commit()
    filled, _ = get(world)
    assert len(filled) == len(before) + 1 and filled.index[-1] == before.index[-1]
    db.execute(delete(Candle).where(Candle.broker_symbol_id == bs.id,
                                    Candle.open_time == filler))
    db.commit()
    again, _ = get(world)
    pd.testing.assert_frame_equal(again, before)
    assert cache.hits == 0


def test_symbols_never_share_results(world):
    db, _, _, bs, cache = world
    other_id = db.scalar(select(BrokerSymbol.id).where(BrokerSymbol.id != bs.id))
    assert db.scalar(select(func.count()).select_from(Candle).where(
        Candle.broker_symbol_id == other_id, Candle.timeframe == Timeframe.M5)) > 0
    e = engine_from_db(db)
    cache.get(db, bs.id, Timeframe.M5, e, 0, "none")
    cache.get(db, other_id, Timeframe.M5, e, 0, "none")
    assert cache.hits == 0


def test_parameters_offset_and_dst_rule_invalidate(world):
    _, _, _, _, cache = world
    get(world)
    get(world, engine=TechnicalAnalysisEngine({"swing_lookback": 5}))
    get(world, engine=TechnicalAnalysisEngine({"swing_lookback": 5}), offset=120)
    get(world, engine=TechnicalAnalysisEngine({"swing_lookback": 5}), offset=120, rule="us")
    assert cache.hits == 0 and cache.recomputed == {"M5": 4}


def test_stored_analysis_is_redone_after_a_parameter_change(world):
    db, _, acc, bs, _ = world
    assert TechnicalAnalysisEngine().version == VERSION          # defaults: label unchanged
    args = (db, bs, Timeframe.D1, 0, "none")
    assert analyze_if_stale(*args, engine_from_db(db)) is None   # already current
    strat = db.scalar(select(StrategySetting))
    strat.parameters = {**strat.parameters, "swing_lookback": 5}
    db.commit()
    e = engine_from_db(db)
    assert e.version.startswith(VERSION + "+") and len(e.version) <= 20
    assert analyze_if_stale(*args, e).analyzer_version == e.version


def test_failed_recomputation_never_leaves_the_old_result(world, monkeypatch):
    db, _, _, bs, cache = world
    get(world)
    add_bar(db, bs)
    with monkeypatch.context() as m:
        m.setattr(engine_mod.TechnicalAnalysisEngine, "analyze",
                  lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bug")))
        for _ in range(2):
            with pytest.raises(RuntimeError):
                get(world)
    frame, analysis = get(world)
    assert analysis.as_of == frame.index[-1] and cache.hits == 0


def test_callers_cannot_change_the_cached_frame(world):
    frame, _ = get(world)
    good = float(frame["close"].iloc[-1])
    frame["close"] = 0.0
    frame.iloc[0, 0] = -1.0
    again, _ = get(world)
    assert float(again["close"].iloc[-1]) == good and float(again.iloc[0, 0]) != -1.0


def test_old_data_still_fails_the_freshness_check_when_reused(world):
    db, fake, acc, bs, cache = world
    signals.evaluate(db, bs, acc, fake.now, cache)
    later = fake.now + timedelta(hours=3)
    ev = signals.evaluate(db, bs, acc, later, cache)
    assert cache.hits == 5 and ev.decision.reason == "stale_data"


def test_worker_shares_one_analysis_between_storage_and_strategy(db):
    fake = exness()
    w = make_worker(BrokerCode.EXNESS, fake)
    w.tick()
    assert w.analysis.recomputed == {tf.value: 3 for tf in Timeframe}     # 3 symbols, once each
    assert w.analysis.hits == 15                                          # strategy reused all
    fake.now += timedelta(minutes=5)
    w._last_history_sync = None
    w.tick()
    assert w.analysis.recomputed == {"M5": 6, **{tf.value: 3 for tf in HTF}}
    assert db.scalar(select(func.count()).select_from(MarketAnalysis)) == 18


def test_cache_can_be_switched_off(db):
    s = Settings(_env_file=None, exness_mt5_terminal_path="x", analysis_cache=False)
    w = make_worker(BrokerCode.EXNESS, exness())
    assert type(w)(w.broker_code, w.adapter, w.Session, s, now=w.now).analysis is None
