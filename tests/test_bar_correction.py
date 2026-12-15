"""Bars cut off by a terminal that had just opened are corrected from the terminal."""

from datetime import UTC, datetime, timedelta

import numpy as np
from sqlalchemy import delete, func, select

from app.domain import BrokerCode, ConnectionStatus, Timeframe
from app.models import AuditEvent, BrokerSymbol, Candle, MarketAnalysis
from app.strategies import service as signals
from tests.fake_mt5 import FakeMT5
from tests.test_worker import make_worker as plain_worker


def make_worker(code, fake, settle=120):
    w = plain_worker(code, fake)
    w.settings = w.settings.model_copy(update={"worker_settle_s": settle})
    return w


def bar(db, sym, tf, t):
    db.expire_all()
    return db.scalar(select(Candle).join(BrokerSymbol, Candle.broker_symbol_id == BrokerSymbol.id)
                     .where(BrokerSymbol.symbol == sym, Candle.timeframe == tf,
                            Candle.open_time == t))


def count(db, model):
    return db.scalar(select(func.count()).select_from(model))


def corrections(db):
    db.expire_all()
    return db.scalars(select(AuditEvent).where(AuditEvent.action == "bars_corrected")).all()


def saved_copy(fake, until):
    """Until then the terminal shows the newest completed bar with a cut-off close."""
    real = fake.copy_rates_from_pos

    def rates(symbol, timeframe, start, count):
        r = real(symbol, timeframe, start, count)
        if fake.now < until and start == 1 and len(r):
            r = np.array(r, copy=True)
            r["close"][-1] = r["close"][-1] + 1.5
        return r
    fake.copy_rates_from_pos = rates


M5 = datetime(2026, 12, 9, 14, 0, tzinfo=UTC)         # newest completed at 14:07:30
D1 = datetime(2026, 12, 7, 22, 0, tzinfo=UTC)         # newest completed day, server UTC+2


def test_cut_off_bars_are_corrected_before_anything_is_decided(db, monkeypatch):
    fake = FakeMT5()
    start = fake.now
    saved_copy(fake, start + timedelta(seconds=20))
    w = make_worker(BrokerCode.EXNESS, fake)
    seen, protected = [], []
    real = signals.evaluate

    def spy(db, bs, acc, now=None, cache=None):
        ev = real(db, bs, acc, now, cache)
        seen.append((fake.now - start, float(ev.view.frames[Timeframe.D1]["close"].iloc[-1])))
        return ev
    monkeypatch.setattr(signals, "evaluate", spy)
    monkeypatch.setattr(w.monitor, "run", lambda *a, **k: protected.append(fake.now))
    w.tick()
    wrong = float(bar(db, "XAUUSDm", Timeframe.D1, D1).close)
    assert count(db, MarketAnalysis) == 0                        # nothing analysed either
    for _ in range(130):
        fake.now += timedelta(seconds=1)
        assert w.tick() is ConnectionStatus.CONNECTED
    assert float(bar(db, "XAUUSDm", Timeframe.D1, D1).close) == wrong - 1.5
    assert len(corrections(db)) == 3 * len(Timeframe)
    assert seen and all(s[0] >= timedelta(seconds=120) and s[1] == wrong - 1.5 for s in seen)
    assert len(protected) == 9                                   # every 15 s, settling or not


def test_settling_starts_again_after_a_lost_connection(db, monkeypatch):
    fake = FakeMT5()
    w = make_worker(BrokerCode.EXNESS, fake)
    for _ in range(10):
        w.tick()
        fake.now += timedelta(seconds=15)
    assert not w._settling()
    fake.terminal_connected = False
    w.tick()
    fake.terminal_connected = True
    fake.now += timedelta(seconds=5)
    w.tick()
    assert w._settling() and w._last_history_sync is None


def test_unchanged_bars_are_left_alone(db):
    fake = FakeMT5()
    w = make_worker(BrokerCode.EXNESS, fake)
    w.tick()
    ids = db.scalar(select(func.sum(Candle.id)))
    for _ in range(4):
        fake.now += timedelta(seconds=15)
        w.tick()
    db.expire_all()
    assert corrections(db) == [] and db.scalar(select(func.sum(Candle.id))) == ids


def test_a_restart_repairs_older_wrong_and_missing_bars(db):
    fake = FakeMT5()
    make_worker(BrokerCode.EXNESS, fake).tick()
    old, gap = M5 - timedelta(hours=20), M5 - timedelta(hours=10)
    good = float(bar(db, "XAUUSDm", Timeframe.M5, old).close)
    bar(db, "XAUUSDm", Timeframe.M5, old).close = good + 3
    db.commit()
    db.execute(delete(Candle).where(Candle.id == bar(db, "XAUUSDm", Timeframe.M5, gap).id))
    db.commit()
    make_worker(BrokerCode.EXNESS, fake).tick()
    assert float(bar(db, "XAUUSDm", Timeframe.M5, old).close) == good
    assert bar(db, "XAUUSDm", Timeframe.M5, gap) is not None
    assert "1 corrected, 1 added" in corrections(db)[0].message


def test_a_bad_bar_from_the_terminal_never_replaces_a_good_one(db):
    fake = FakeMT5()
    w = make_worker(BrokerCode.EXNESS, fake)
    w.tick()
    good = float(bar(db, "XAUUSDm", Timeframe.M5, M5).close)
    real = fake.copy_rates_from_pos

    def broken(symbol, timeframe, start, count):
        r = np.array(real(symbol, timeframe, start, count), copy=True)
        r["high"] = 1.0                                                 # high below low
        return r
    fake.copy_rates_from_pos = broken
    fake.now += timedelta(seconds=15)
    w.tick()
    assert float(bar(db, "XAUUSDm", Timeframe.M5, M5).close) == good and corrections(db) == []


def test_after_settling_the_catch_up_returns_to_its_normal_cadence(db):
    fake = FakeMT5()
    w = make_worker(BrokerCode.EXNESS, fake)
    syncs = []
    real = w._sync_history
    w._sync_history = lambda d: syncs.append(fake.now) or real(d)
    for _ in range(40):                                                 # ten minutes
        w.tick()
        fake.now += timedelta(seconds=15)
    start = syncs[0]
    assert sum(s - start < timedelta(minutes=2) for s in syncs) == 8
    assert [s - start for s in syncs if s - start >= timedelta(minutes=2)] == [
        timedelta(minutes=2), timedelta(minutes=7)]
