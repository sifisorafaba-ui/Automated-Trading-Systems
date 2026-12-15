"""Redesign Phase 3: the unchanged strict strategy, run as soon as an M5 bar closes."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.brokers.mt5_adapter import MT5Adapter
from app.brokers.worker import BrokerWorker
from app.core.config import Settings
from app.db.session import SessionLocal
from app.domain import BrokerCode, ConnectionStatus, Direction, Timeframe
from app.market_data.service import bar_missing
from app.models import AuditEvent, BrokerSymbol, Candle, Trade, TradingSignal
from app.strategies import service as signals
from app.strategies.interfaces import NoTrade, SignalCandidate
from app.strategies.mtf_price_action import MtfPriceActionStrategy
from tests.fake_mt5 import FakeBroker, FakeMT5
from tests.test_risk_engine import go_live

PATH = "C:/MT5/Exness/terminal64.exe"
CLOSE = datetime(2026, 12, 9, 14, 10, tzinfo=UTC)          # M5 only
HOUR = datetime(2026, 12, 9, 15, 0, tzinfo=UTC)            # M5, M15 and H1 close together


def worker(fake, **kw):
    s = Settings(_env_file=None, exness_mt5_terminal_path=PATH, order_verify_delay_s=0, **kw)
    return BrokerWorker(BrokerCode.EXNESS,
                        MT5Adapter(fake, PATH, clock=lambda: fake.now.timestamp()),
                        SessionLocal, s, now=lambda: fake.now)


def at(w, fake, when, seconds=0.0):
    fake.now = when + timedelta(seconds=seconds)
    assert w.tick() is ConnectionStatus.CONNECTED


@pytest.fixture()
def seen(monkeypatch):
    """Records what the strategy was given: (symbol, newest bar per timeframe, time)."""
    calls = []
    real = MtfPriceActionStrategy.evaluate

    def spy(self, view, ctx, now, parameters=None):
        calls.append((ctx.symbol, {tf: view.frames[tf].index[-1].to_pydatetime()
                                   for tf in Timeframe}, now))
        return real(self, view, ctx, now, parameters)
    monkeypatch.setattr(MtfPriceActionStrategy, "evaluate", spy)
    return calls


def test_strategy_runs_seconds_after_the_close_once_per_bar(db, seen):
    fake = FakeMT5()
    w = worker(fake)
    w.tick()                                              # first full cycle, 14:07:30
    assert len(seen) == 3
    seen.clear()
    for s in (-60, -1, 0, 1):                             # tick (2 s old) not past the close
        at(w, fake, CLOSE, s)
    assert seen == []
    for s in (3, 4, 5, 20, 60, 200):                      # includes full cycles
        at(w, fake, CLOSE, s)
    assert sorted(c[0] for c in seen) == ["US30m", "USTECm", "XAUUSDm"]
    assert all(c[1][Timeframe.M5] == CLOSE - timedelta(minutes=5) for c in seen)
    assert all(c[2] == CLOSE + timedelta(seconds=3) for c in seen)
    assert w.market.metrics.summary()["decide_s"]["p50"] <= 3.0


def test_the_300s_cycle_never_evaluates_a_bar_again(db, seen):
    fake = FakeMT5()
    w = worker(fake)
    w.tick()
    at(w, fake, CLOSE, 3)
    seen.clear()
    w._last_history_sync = None
    at(w, fake, CLOSE, 30)
    assert seen == []


def test_the_forming_bar_is_never_evaluated(db, seen):
    """Even if a bar that has not closed yet were stored (clock-skew tolerance is 60 s)."""
    fake = FakeMT5()
    w = worker(fake)
    w.tick()
    seen.clear()
    for bs in db.scalars(select(BrokerSymbol)):
        db.add(Candle(broker_symbol_id=bs.id, timeframe=Timeframe.M5,
                      open_time=CLOSE - timedelta(minutes=5), open=1, high=2, low=1, close=2,
                      tick_volume=1, spread_points=1))
    db.commit()
    w.market.symbols.clear()
    for s in (-40, -20, -3):
        at(w, fake, CLOSE, s)
    assert seen == []
    at(w, fake, CLOSE, 3)
    assert len(seen) == 3


def hold_back(fake, tf_code, until):
    """The terminal delivers this timeframe's new bar only from `until` on."""
    real = fake.copy_rates_from_pos

    def rates(symbol, timeframe, start, count):
        if timeframe == tf_code and fake.now < until:
            now, fake.now = fake.now, HOUR - timedelta(seconds=10)
            try:
                return real(symbol, timeframe, start, count)
            finally:
                fake.now = now
        return real(symbol, timeframe, start, count)
    fake.copy_rates_from_pos = rates


def test_waits_for_higher_timeframes_that_close_with_the_m5_bar(db, seen):
    fake = FakeMT5()
    w = worker(fake)
    fake.now = HOUR - timedelta(minutes=2)
    w.tick()
    seen.clear()
    hold_back(fake, fake.TIMEFRAME_H1, HOUR + timedelta(seconds=9))
    for s in range(3, 9):
        at(w, fake, HOUR, s)
    assert seen == []                                     # M5 is stored, H1 is not: wait
    for s in range(9, 20):
        at(w, fake, HOUR, s)
    assert len(seen) == 3
    assert all(c[1][Timeframe.H1] == HOUR - timedelta(hours=1) for c in seen)


def test_a_timeframe_that_never_arrives_means_no_trade(db, seen):
    fake = FakeMT5()
    w = worker(fake)
    fake.now = HOUR - timedelta(minutes=2)
    w.tick()
    seen.clear()
    hold_back(fake, fake.TIMEFRAME_H1, HOUR + timedelta(days=1))
    for s in range(3, 120, 6):
        at(w, fake, HOUR, s)
    assert seen == []
    at(w, fake, HOUR, 121)
    assert len(seen) == 3
    assert set(w._last_decision.values()) == {"stale_data"}


def test_crashing_evaluation_is_not_repeated_every_second(db, monkeypatch):
    fake = FakeMT5()
    w = worker(fake)
    w.tick()
    calls = []

    def boom(*a, **k):
        calls.append(1)
        raise RuntimeError("strategy bug")
    monkeypatch.setattr(signals, "evaluate", boom)
    protected = []
    monkeypatch.setattr(w.monitor, "run", lambda *a, **k: protected.append(fake.now))
    for s in range(3, 64):
        at(w, fake, CLOSE, s)
    assert len(calls) == 3                                # once per symbol
    assert len(protected) == 5                            # every 15 s throughout
    w._last_history_sync = None
    at(w, fake, CLOSE, 80)
    assert len(calls) == 6                                # the 300 s cycle retries once


def test_protection_runs_before_the_decision_in_the_same_cycle(db, monkeypatch):
    fake = FakeMT5()
    w = worker(fake)
    w.tick()
    order = []
    monkeypatch.setattr(w.monitor, "run", lambda *a, **k: order.append("protect"))
    monkeypatch.setattr(w, "_run_strategy", lambda *a, **k: order.append("strategy"))
    at(w, fake, CLOSE, 3)
    assert order[0] == "protect" and "strategy" in order


@pytest.mark.parametrize("off", [{"strategy_on_bar_close": False}, {"market_fast_sync": False}])
def test_switched_off_the_strategy_waits_for_the_300s_cycle(db, seen, off):
    fake = FakeMT5()
    w = worker(fake, **off)
    w.tick()                                              # 14:07:30
    seen.clear()
    for s in (3, 20, 60, 140):
        at(w, fake, CLOSE, s)
    assert seen == []
    at(w, fake, CLOSE, 156)                               # over 300 s after 14:07:30
    assert len(seen) == 3


def utc(*a):
    return datetime(*a, tzinfo=UTC)


@pytest.mark.parametrize("last,tf,now,missing", [
    # ordinary: expected from the moment it closes, not before
    (utc(2026, 12, 15, 6), Timeframe.H1, utc(2026, 12, 15, 7, 59, 59), False),
    (utc(2026, 12, 15, 6), Timeframe.H1, utc(2026, 12, 15, 8), True),
    (utc(2026, 12, 15, 7), Timeframe.H1, utc(2026, 12, 15, 8), False),
    # weekend, server UTC+2: Friday's last H4 opened 20:00 server
    (utc(2026, 12, 11, 18), Timeframe.H4, utc(2026, 12, 14, 1, 59), False),
    (utc(2026, 12, 11, 18), Timeframe.H4, utc(2026, 12, 14, 2), True),
    # the US clock change of 1 Nov 2026: server UTC+3 on Friday, UTC+2 on Monday
    (utc(2026, 10, 30, 17), Timeframe.H4, utc(2026, 11, 2, 1, 59), False),
    (utc(2026, 10, 30, 17), Timeframe.H4, utc(2026, 11, 2, 2), True),
    (utc(2026, 10, 29, 21), Timeframe.D1, utc(2026, 11, 2, 21, 59), False),
    (utc(2026, 10, 29, 21), Timeframe.D1, utc(2026, 11, 2, 22), True),
    # and back on 14 Mar 2027: UTC+2 on Friday, UTC+3 on Monday
    (utc(2027, 3, 12, 18), Timeframe.H4, utc(2027, 3, 15, 0, 59), False),
    (utc(2027, 3, 12, 18), Timeframe.H4, utc(2027, 3, 15, 1), True),
])
def test_missing_bars_are_counted_in_broker_time(last, tf, now, missing):
    assert bar_missing(last, tf, now, 120, "us") is missing


def test_a_symbol_without_bars_is_missing_them():
    assert bar_missing(None, Timeframe.D1, utc(2026, 12, 15))


# ---- orders -----------------------------------------------------------------------------
@pytest.fixture()
def live(db, monkeypatch):
    """Demo trading on, and a strategy that always wants to buy gold on the newest M5 bar."""
    fake = FakeBroker()
    w = worker(fake, trading_enabled=True)
    w.tick()
    go_live(db)
    from app.services import controls
    controls.get_controls(db).auto_trading_enabled = True
    db.commit()

    def always_buy(self, view, ctx, now, parameters=None):
        if ctx.symbol != "XAUUSDm":
            return NoTrade("other", "setup")
        t = view.frames[Timeframe.M5].index[-1].to_pydatetime()
        return SignalCandidate(
            signal_uid=f"t:{t:%H%M}", direction=Direction.BUY, setup_type="bos_retest",
            setup_time=t, trigger_timeframe=Timeframe.M5, trigger_bar_time=t,
            entry_price=Decimal("2650.40"), stop_loss=Decimal("2640.40"),
            take_profit=Decimal("2680.40"), risk_reward=Decimal("3"),
            m15_setup_confirmed=True, m5_entry_confirmed=True, score=Decimal(3))
    monkeypatch.setattr(MtfPriceActionStrategy, "evaluate", always_buy)
    return fake, w


def opens(fake):
    return [r for r in fake.sent if r["action"] != 6 and "position" not in r]


def test_one_bar_sends_exactly_one_protected_order(db, live):
    fake, w = live
    for s in range(3, 40):
        at(w, fake, CLOSE, s)
    w._last_history_sync = None
    at(w, fake, CLOSE, 45)
    db.expire_all()
    assert len(opens(fake)) == 1 and opens(fake)[0]["sl"] == 2640.40
    trade = db.scalar(select(Trade))
    assert trade.status.value == "open" and trade.stop_verified_at is not None


def test_a_restarted_worker_does_not_repeat_the_order(db, live):
    fake, w = live
    at(w, fake, CLOSE, 3)
    assert len(opens(fake)) == 1
    for ticket in list(fake.open_positions):              # even with no position in the way
        fake.close(ticket, 2650.0)
    again = worker(fake, trading_enabled=True)
    for s in range(6, 40):
        at(again, fake, CLOSE, s)
    db.expire_all()
    assert len(opens(fake)) == 1
    assert db.scalar(select(func.count()).select_from(TradingSignal)) == 1


def test_emergency_stop_blocks_decisions_on_bar_close(db, live):
    from app.services import controls
    fake, w = live
    controls.emergency_stop(db, "tester", "x")
    db.commit()
    at(w, fake, CLOSE, 3)
    assert opens(fake) == []
    assert db.scalar(select(func.count()).select_from(AuditEvent).where(
        AuditEvent.action == "signal_confirmed")) == 1    # recorded, not sent
