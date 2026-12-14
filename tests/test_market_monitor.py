"""Redesign Phase 1: tick monitoring and incremental completed-bar sync."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.brokers.interfaces import Bar, BrokerError, MarketTick
from app.brokers.market_monitor import MarketMonitor
from app.brokers.mt5_adapter import MT5Adapter
from app.brokers.worker import INITIAL_BARS, BrokerWorker, _insert_bars
from app.core.config import Settings
from app.db.session import SessionLocal
from app.domain import BrokerCode, ConnectionStatus, Timeframe
from app.models import AccountSnapshot, Candle
from tests.fake_mt5 import FakeMT5, Tick

SETTINGS = Settings(_env_file=None, exness_mt5_terminal_path="C:/MT5/Exness/terminal64.exe")


def adapter(fake):
    return MT5Adapter(fake, "C:/MT5/Exness/terminal64.exe", clock=lambda: fake.now.timestamp())


def connected(fake):
    fake.initialize()
    return adapter(fake)


def worker(fake, settings=SETTINGS):
    return BrokerWorker(BrokerCode.EXNESS, adapter(fake), SessionLocal, settings,
                        now=lambda: fake.now)


def m5_count(db):
    return db.scalar(select(func.count()).select_from(Candle)
                     .where(Candle.timeframe == Timeframe.M5))


def last_m5(db, symbol_id=None):
    q = select(func.max(Candle.open_time)).where(Candle.timeframe == Timeframe.M5)
    if symbol_id:
        q = q.where(Candle.broker_symbol_id == symbol_id)
    v = db.scalar(q)
    return v.replace(tzinfo=UTC) if v.tzinfo is None else v


# ---- adapter ------------------------------------------------------------------------------
def test_latest_tick_is_in_utc_with_age_and_call_time():
    fake = FakeMT5(server_offset_min=120)                  # server UTC+2
    t = connected(fake).latest_tick("XAUUSDm", 120, "none")
    assert t.time_utc == fake.now.replace(microsecond=0) - timedelta(seconds=2)
    assert t.age_s == pytest.approx(2.0) and t.call_ms >= 0
    assert t.spread == Decimal("0.30")


def test_latest_tick_uses_milliseconds_when_available():
    fake = FakeMT5(server_offset_min=0)
    ms = int(fake.now.timestamp() * 1000) - 1250
    fake.symbol_info_tick = lambda name: type("T", (), {"time": ms // 1000, "time_msc": ms,
                                                        "bid": 1.0, "ask": 1.1})()
    t = connected(fake).latest_tick("XAUUSDm", 0)
    assert t.age_s == pytest.approx(1.25)


@pytest.mark.parametrize("bid,ask", [(0.0, 1.0), (2.0, 1.0)])
def test_invalid_or_missing_quotes_raise(bid, ask):
    fake = FakeMT5()
    fake.symbol_info_tick = lambda name: Tick(fake._server_epoch(), bid, ask)
    with pytest.raises(BrokerError):
        connected(fake).latest_tick("XAUUSDm", 120)
    fake.symbol_info_tick = lambda name: None
    with pytest.raises(BrokerError):
        connected(fake).latest_tick("XAUUSDm", 120)


def test_forming_bar_open():
    fake = FakeMT5(server_offset_min=120)           # now 14:07:30 UTC -> M5 forming 14:05
    assert connected(fake).forming_bar_open("XAUUSDm", Timeframe.M5, 120) == \
        datetime(2026, 12, 9, 14, 5, tzinfo=UTC)


# ---- worker fast path ------------------------------------------------------------------------
def started(db):
    """Worker after its first full cycle at 14:07:30 UTC (last completed M5 opened 14:00)."""
    fake = FakeMT5()
    w = worker(fake)
    assert w.tick() is ConnectionStatus.CONNECTED
    assert last_m5(db) == datetime(2026, 12, 9, 14, 0, tzinfo=UTC)
    return fake, w


def test_completed_bar_is_stored_seconds_after_the_close(db):
    fake, w = started(db)
    fake.now = datetime(2026, 12, 9, 14, 10, 3, tzinfo=UTC)    # tick at 14:10:01
    w.tick()                                                    # fast poll, not a full cycle
    db.expire_all()
    assert last_m5(db) == datetime(2026, 12, 9, 14, 5, tzinfo=UTC)
    det = w.market.metrics.summary()["detect_s"]["M5"]
    assert det["max"] == pytest.approx(3.0)                    # bar close -> stored
    assert w.market.metrics.summary()["detect_s"].keys() == {"M5"}   # M15 not due yet


def test_nothing_is_fetched_before_the_close_or_while_the_market_is_quiet(db):
    fake, w = started(db)
    calls = []
    orig = fake.copy_rates_from_pos
    fake.copy_rates_from_pos = lambda *a: calls.append(a) or orig(*a)
    fake.now = datetime(2026, 12, 9, 14, 9, 59, tzinfo=UTC)
    w.tick()
    assert calls == []
    fake.now = datetime(2026, 12, 9, 14, 10, 30, tzinfo=UTC)
    fake.tick_lag_s = 3600                                      # last tick an hour old
    w.tick()
    assert calls == [] and w.market.symbols and all(s.stale for s in w.market.symbols.values())


def test_repeated_polls_never_duplicate_bars(db):
    fake, w = started(db)
    fake.now = datetime(2026, 12, 9, 14, 10, 3, tzinfo=UTC)
    w.tick()
    n = m5_count(db)
    w.market.configure([(s.broker_symbol_id, s.symbol) for s in w.market.symbols.values()])
    for _ in range(3):                                          # cache dropped, re-polled
        w.tick()
    db.expire_all()
    assert m5_count(db) == n


def test_fast_poll_failure_never_stops_the_slow_cycle_or_protection(db, monkeypatch):
    fake, w = started(db)
    runs = []
    monkeypatch.setattr(w.monitor, "run", lambda *a, **k: runs.append(1))

    def boom(*a, **k):
        raise RuntimeError("poll bug")
    monkeypatch.setattr(w.market, "poll", boom)
    before = db.scalar(select(func.count()).select_from(AccountSnapshot))
    fake.now += timedelta(seconds=SETTINGS.worker_heartbeat_s)
    assert w.tick() is ConnectionStatus.CONNECTED
    db.expire_all()
    assert runs == [1]
    assert db.scalar(select(func.count()).select_from(AccountSnapshot)) == before + 1


def test_lost_terminal_during_poll_reconnects(db):
    fake, w = started(db)
    fake.terminal_connected = False
    fake.now += timedelta(seconds=1)
    assert w.tick() is ConnectionStatus.DISCONNECTED


def test_slow_cycle_keeps_its_cadence(db):
    fake, w = started(db)
    heartbeats = lambda: db.scalar(select(func.count()).select_from(AccountSnapshot))  # noqa: E731
    n = heartbeats()
    for _ in range(5):                                          # five 1-second polls
        fake.now += timedelta(seconds=1)
        w.tick()
    db.expire_all()
    assert heartbeats() == n
    assert w.next_delay_s(ConnectionStatus.CONNECTED) == SETTINGS.market_poll_s


def test_kill_switch_restores_the_previous_behaviour(db):
    fake = FakeMT5()
    s = Settings(_env_file=None, exness_mt5_terminal_path="C:/MT5/Exness/terminal64.exe",
                 market_fast_sync=False)
    w = worker(fake, s)
    called = []
    w.adapter.latest_tick = lambda *a: called.append(a)
    w.tick()
    w.tick()
    db.expire_all()
    assert called == [] and w.next_delay_s(ConnectionStatus.CONNECTED) == s.worker_heartbeat_s
    assert db.scalar(select(func.count()).select_from(AccountSnapshot)) == 2   # full cycles


def test_poll_interval_cannot_exceed_heartbeat():
    with pytest.raises(ValueError):
        Settings(_env_file=None, market_poll_s=30, worker_heartbeat_s=15)


# ---- monitor unit: gaps and retries -------------------------------------------------------
class StubAdapter:
    def __init__(self, tick_time, forming=None):
        self.tick_time, self.forming, self.fetches = tick_time, forming, 0

    def latest_tick(self, symbol, offset, rule="none"):
        return MarketTick(symbol, Decimal(1), Decimal("1.1"), self.tick_time,
                          self.tick_time + timedelta(seconds=1), 0.1)

    def bars(self, *a):
        self.fetches += 1
        return []                                      # broker has nothing new

    def forming_bar_open(self, *a):
        return self.forming

    def is_connected(self):
        return True


def _one_symbol(db):
    """A real broker symbol whose last stored M5 bar opened at 14:00 UTC."""
    _, w = started(db)
    st = next(iter(w.market.symbols.values()))
    return st.broker_symbol_id


def test_missing_bar_uses_the_forming_bar_instead_of_hammering(db):
    bs_id = _one_symbol(db)
    now = datetime(2026, 12, 9, 14, 12, tzinfo=UTC)
    # the 14:05 bar never existed (no trades); the bar now forming opened 14:10
    ad = StubAdapter(now - timedelta(seconds=1), forming=datetime(2026, 12, 9, 14, 10,
                                                                  tzinfo=UTC))
    mon = MarketMonitor(ad, _insert_bars, INITIAL_BARS, 60)
    mon.configure([(bs_id, "X")])
    with SessionLocal() as s:
        for i in range(10):
            mon.poll(s, 0, "none", now + timedelta(seconds=i))
    assert ad.fetches == 1                                  # one miss, then wait for 14:15
    assert mon.symbols[bs_id].due[Timeframe.M5] == datetime(2026, 12, 9, 14, 15, tzinfo=UTC)


def test_bar_not_built_yet_retries_with_backoff(db):
    bs_id = _one_symbol(db)
    now = datetime(2026, 12, 9, 14, 10, 1, tzinfo=UTC)
    ad = StubAdapter(now, forming=datetime(2026, 12, 9, 14, 5, tzinfo=UTC))   # not rolled yet
    mon = MarketMonitor(ad, _insert_bars, INITIAL_BARS, 60)
    mon.configure([(bs_id, "X")])
    with SessionLocal() as s:
        for i in range(4):                              # t+0, +1, +2, +3 seconds
            mon.poll(s, 0, "none", now + timedelta(seconds=i))
    assert ad.fetches == 3                              # +0, +1 (1 s), +3 (2 s back-off)


def test_bar_objects_reuse_existing_validation(db):
    rejected = []
    mon = MarketMonitor(None, _insert_bars, INITIAL_BARS, 60,
                        on_rejected=lambda db, sym, tf, r: rejected.append(r))
    bad = Bar(datetime(2026, 12, 9, 14, 5, tzinfo=UTC), Decimal(2), Decimal(1), Decimal(3),
              Decimal(2), 1)                            # high below low
    with SessionLocal() as s:
        n, why = mon.insert(s, 1, Timeframe.M5, [bad], None, 0, "none",
                            datetime(2026, 12, 9, 15, tzinfo=UTC))
    assert n == 0 and why
