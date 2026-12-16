"""Two broker workers competing for the same remaining risk, on a real PostgreSQL server.

SQLite cannot show this, so the tests are skipped unless TEST_POSTGRES_URL names an EMPTY,
disposable database (its name must contain "test"; every table in it is dropped):

    $env:TEST_POSTGRES_URL = "postgresql+psycopg://user:password@localhost:5433/ats_test"
"""

import os
import threading
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import create_engine, func, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from app.brokers.interfaces import MarketTick
from app.core.config import Settings
from app.db.base import Base
from app.db.seed import seed
from app.domain import (
    AccountMode,
    Bias,
    BrokerCode,
    Direction,
    ReservationStatus,
    SignalStatus,
    Timeframe,
)
from app.execution.engine import ExecutionEngine
from app.models import (
    AccountSnapshot,
    Broker,
    BrokerSymbol,
    Instrument,
    RiskReservation,
    RiskSetting,
    StrategySetting,
    Trade,
    TradingAccount,
    TradingControl,
    TradingSignal,
)
from app.risk.engine import RiskEngine

URL = os.environ.get("TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_POSTGRES_URL not set")
ON = Settings(_env_file=None, trading_enabled=True, order_verify_delay_s=0, news_provider=None)
OPEN = (ReservationStatus.RESERVED, ReservationStatus.ACTIVE)


class Terminal:
    """Just enough of an adapter: risk of 1% per trade, fills at once, can be told to hang."""

    def __init__(self, equity=D("100000")):
        self.equity, self.hang, self.sent, self._pos = equity, None, 0, {}

    def _wait(self):
        if self.hang:
            self.hang.wait(30)

    def account(self):
        from types import SimpleNamespace as N
        return N(equity=self.equity, margin_free=self.equity, trade_allowed=True)

    def latest_tick(self, symbol, *_):
        self._wait()
        now = datetime.now(UTC)
        return MarketTick(symbol, D("2650.10"), D("2650.40"), now, now, 0.1)

    def calc_profit(self, symbol, direction, volume, o, c):
        sign = 1 if direction is Direction.BUY else -1
        return sign * (c - o) * volume * 100

    def calc_margin(self, *a):
        time.sleep(0.005)                       # widen the race
        return D("1")

    def positions(self, *_):
        return []

    def check_order(self, req):
        from app.brokers.interfaces import BrokerResult
        return BrokerResult(True, 0, "ok")

    def send_order(self, req):
        from app.brokers.interfaces import BrokerResult
        self.sent += 1
        return BrokerResult(False, 10012, "timeout", ambiguous=True)     # risk stays held


@pytest.fixture()
def pg():
    assert "test" in (make_url(URL).database or ""), "refusing to wipe a non-test database"
    engine = create_engine(URL, pool_size=20)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with Session() as db:
        seed(db, ON)
        db.execute(update(TradingControl).values(auto_trading_enabled=True))
        db.execute(update(RiskSetting).values(approved=True))
        for code in (BrokerCode.RCG, BrokerCode.EXNESS):
            acc = TradingAccount(broker_id=db.scalar(select(Broker.id).where(
                Broker.code == code)), login=hash(code) % 10**6, server=code.value,
                label=code.value, currency="ZAR", trading_enabled=True, mode=AccountMode.DEMO,
                server_utc_offset_min=0)
            db.add(acc)
            db.flush()
            db.add(AccountSnapshot(account_id=acc.id, taken_at=datetime.now(UTC),
                                   balance=D("100000"), equity=D("100000"), margin=D(0),
                                   margin_free=D("100000"), profit=D(0)))
            for inst in db.scalars(select(Instrument)):
                db.add(BrokerSymbol(account_id=acc.id, instrument_id=inst.id,
                                    symbol=inst.code.value, digits=2, trading_enabled=True,
                                    volume_min=D("0.01"), volume_step=D("0.01"),
                                    volume_max=D("100"), trade_mode=4))
        db.commit()
    yield Session
    Base.metadata.drop_all(engine)
    engine.dispose()


def signals(Session, per_pair=1, directions=(Direction.BUY, Direction.SELL)):
    """(account id, signal id) for every account, instrument and direction."""
    out = []
    with Session() as db:
        strat = db.scalar(select(StrategySetting.id))
        for bs in db.scalars(select(BrokerSymbol)).all():
            for d in directions:
                for i in range(per_pair):
                    buy = d is Direction.BUY
                    s = TradingSignal(
                        signal_uid=f"{bs.id}-{d.value}-{i}", strategy_setting_id=strat,
                        opportunity_key=f"{bs.symbol}:{d.value}:x:{i}",
                        account_id=bs.account_id, instrument_id=bs.instrument_id,
                        broker_symbol_id=bs.id, direction=d, setup_type="bos_retest",
                        trigger_timeframe=Timeframe.M5,
                        trigger_bar_time=datetime.now(UTC) - timedelta(minutes=5),
                        d1_bias=Bias.BULLISH, h4_bias=Bias.BULLISH, h1_bias=Bias.BULLISH,
                        entry_price=D("2650"), stop_loss=D("2640" if buy else "2660"),
                        take_profit=D("2680" if buy else "2620"), risk_reward=D("2.9"),
                        status=SignalStatus.CONFIRMED)
                    db.add(s)
                    db.flush()
                    out.append((s.account_id, s.id))
        db.commit()
    return out


def run_all(Session, jobs, terminals, settings=ON):
    start, errors = threading.Barrier(len(jobs)), []

    def one(account_id, signal_id):
        try:
            with Session() as db:
                sig = db.get(TradingSignal, signal_id)
                start.wait()
                ExecutionEngine(settings, sleep=lambda s: None).execute(
                    db, sig, terminals[account_id], datetime.now(UTC))
        except Exception as exc:
            errors.append(exc)
    threads = [threading.Thread(target=one, args=j) for j in jobs]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    return errors


@pytest.mark.parametrize("round_", range(10))
def test_simultaneous_workers_never_exceed_the_combined_limits(pg, round_):
    jobs = signals(pg)                          # 2 accounts x 3 instruments x 2 directions
    terminals = {a: Terminal() for a, _ in jobs}
    assert run_all(pg, jobs, terminals) == []
    with pg() as db:
        rows = db.execute(select(RiskReservation.risk_amount, TradingSignal.direction,
                                 TradingSignal.instrument_id, Instrument.code,
                                 RiskReservation.account_id)
                          .join(TradingSignal, TradingSignal.id == RiskReservation.signal_id)
                          .join(Instrument, Instrument.id == TradingSignal.instrument_id)
                          .where(RiskReservation.status.in_(OPEN))).all()
        total = sum(r.risk_amount for r in rows)
        assert rows and total <= D("200000") * 2 / 100            # 2% of both accounts
        assert len(rows) <= 4                                     # max open trades
        assert len({(r.account_id, r.instrument_id) for r in rows}) == len(rows)
        for group in ({"US30", "NAS100"}, {"XAUUSD"}):
            for d in Direction:
                assert sum(r.risk_amount for r in rows if r.code.value in group
                           and r.direction is d) <= D("200000") * D("1.5") / 100
        # nothing was sent without a reservation behind it
        assert sum(t.sent for t in terminals.values()) == len(rows)
        assert db.scalar(select(func.count()).select_from(Trade)) == len(rows)


def test_without_the_lock_the_limits_would_break(pg, monkeypatch):
    """Proof that the stress test can fail: the same race with the lock taken away."""
    monkeypatch.setattr("app.risk.engine.text", lambda sql: __import__("sqlalchemy").text(
        "SELECT pg_sleep(0.05), CAST(:k AS bigint)" if "advisory" in sql else sql))
    jobs = signals(pg)
    run_all(pg, jobs, {a: Terminal() for a, _ in jobs})
    with pg() as db:
        assert db.scalar(select(func.count()).select_from(RiskReservation)) > 4


def test_two_strategies_racing_for_one_setup_give_one_trade(pg):
    jobs = signals(pg, per_pair=8, directions=(Direction.BUY,))
    with pg() as db:
        db.execute(update(TradingSignal).values(opportunity_key="same"))
        bs = db.scalar(select(BrokerSymbol))
        mine = [(a, s) for a, s in jobs
                if db.get(TradingSignal, s).broker_symbol_id == bs.id]
        db.commit()
    terminals = {a: Terminal() for a, _ in mine}
    assert run_all(pg, mine, terminals) == []
    with pg() as db:
        assert db.scalar(select(func.count()).select_from(Trade)) == 1
        assert db.scalar(select(func.count()).select_from(TradingSignal).where(
            TradingSignal.status == SignalStatus.SUPERSEDED)) == 7


def test_a_frozen_terminal_does_not_block_the_other_broker(pg):
    jobs = signals(pg, directions=(Direction.BUY,))
    (a, sa), (b, sb) = jobs[0], next(j for j in jobs if j[0] != jobs[0][0])
    frozen, fine = Terminal(), Terminal()
    frozen.hang = threading.Event()
    t = threading.Thread(target=run_all, args=(pg, [(a, sa)], {a: frozen}))
    t.start()
    time.sleep(0.5)                             # the first worker is now stuck in its terminal
    try:
        began = time.monotonic()
        assert run_all(pg, [(b, sb)], {b: fine}) == []
        assert time.monotonic() - began < 3 and fine.sent == 1
    finally:
        frozen.hang.set()
        t.join(40)


def test_waiting_for_the_risk_lock_is_bounded(pg):
    from sqlalchemy import text

    from app.risk.engine import ADVISORY_LOCK_KEY
    _, sid = signals(pg)[0]
    s = ON.model_copy(update={"risk_lock_timeout_ms": 300})
    with pg() as holder, pg() as db:
        holder.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": ADVISORY_LOCK_KEY})
        began = time.monotonic()
        with pytest.raises(OperationalError):
            RiskEngine(s).evaluate(db, db.get(TradingSignal, sid), Terminal(), "enforce")
        assert time.monotonic() - began < 3


def test_new_computer_gets_clear_trade_numbers(pg):
    from sqlalchemy import text

    from app.ops.move import TRADE_ID_GAP, activate
    with pg() as db:
        activate(db)
        first = db.scalar(text("SELECT nextval('trades_id_seq')"))
        assert first > TRADE_ID_GAP
        activate(db)                             # running it again never goes back
        assert db.scalar(text("SELECT nextval('trades_id_seq')")) > first
