"""Phase 5: an order is sent at most once, its outcome is always found, one setup gives at most
one trade, and a trade is never written off while it may still be open."""
# ruff: noqa: F811  (the `world` fixture is imported)

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app.brokers.interfaces import BrokerError
from app.domain import ReservationStatus, SignalStatus, TradeEventType, TradeStatus
from app.execution.engine import ExecutionEngine
from app.execution.monitor import TradeMonitor
from app.models import (
    AuditEvent,
    RiskReservation,
    StrategyControl,
    StrategySetting,
    Trade,
    TradingControl,
    TradingSignal,
)
from app.risk.engine import release_stale
from app.strategies.interfaces import opportunity_key
from tests.test_execution import ON, audits, events, execute, world  # noqa: F401
from tests.test_risk_engine import signal

SETUP = "XAUUSDm:BUY:bos_retest:20261209T1345"


@pytest.fixture()
def look(db, world):
    """One worker's monitor, `minutes` after the order."""
    mon = TradeMonitor(ON)

    def run(minutes=0.0):
        return mon.run(db, world["acc"].id, world["adapter"],
                       world["fake"].now + timedelta(minutes=minutes))
    run.mon = mon
    return run


def entries(fake):
    return [r for r in fake.sent if r["action"] == 1 and "position" not in r]


def reservation(db, trade):
    return db.scalar(select(RiskReservation).where(RiskReservation.signal_id == trade.signal_id)
                     .execution_options(populate_existing=True))


# ---- unclear answers ---------------------------------------------------------------------
def test_timeout_after_a_real_fill_is_adopted_and_never_resent(db, world, look):
    f = world["fake"]
    f.silent_fills = True
    out = execute(db, world, signal(db, world))
    assert out.status == "submitted" and len(f.open_positions) == 1
    assert look()["adopted"] == 1
    t = db.get(Trade, out.trade_id)
    assert t.status is TradeStatus.OPEN and t.stop_verified_at
    assert len(entries(f)) == 1 and len(f.open_positions) == 1


@pytest.mark.parametrize("code,outcome", [(10012, "submitted"), (10011, "submitted"),
                                          (10031, "submitted"), (99999, "submitted"),
                                          (10006, "rejected"), (10019, "rejected"),
                                          (10027, "rejected")])
def test_only_known_refusals_release_the_risk(db, world, code, outcome):
    world["fake"].send_retcode = code
    out = execute(db, world, signal(db, world))
    assert out.status == outcome
    held = reservation(db, db.get(Trade, out.trade_id)).status is ReservationStatus.RESERVED
    assert held == (outcome == "submitted")


def test_no_answer_at_all_is_unclear_even_without_an_error_code(db, world):
    f, send = world["fake"], world["fake"].order_send
    f.order_send = lambda req: send(req) and None          # executed, but returns nothing
    assert f.last_error()[0] == 1
    assert execute(db, world, signal(db, world)).status == "submitted"


@pytest.mark.parametrize("filled", [True, False])
def test_crash_while_sending_leaves_a_trade_the_monitor_resolves(db, world, look,
                                                                 filled):
    f = world["fake"]
    f.crash_on_send, f.crash_after_fill = ConnectionError("pipe broke"), filled
    out = execute(db, world, signal(db, world))
    t = db.get(Trade, out.trade_id)
    assert t.status is TradeStatus.SUBMITTED and events(db, t.id) == [TradeEventType.ORDER_SENDING]
    look()
    look(5)
    assert t.status is (TradeStatus.OPEN if filled else TradeStatus.FAILED)
    assert reservation(db, t).status is (ReservationStatus.ACTIVE if filled
                                         else ReservationStatus.RELEASED)
    assert len(entries(f)) == 1


def test_process_killed_between_save_and_send(db, world, look):
    """PENDING means never sent: it must not hold its risk for ever."""
    class Killed(BaseException):
        pass

    def die(_req):
        raise Killed
    world["fake"].order_check = die
    with pytest.raises(Killed):
        execute(db, world, signal(db, world))
    db.rollback()
    t = db.scalar(select(Trade))
    assert t.status is TradeStatus.PENDING
    t.created_at = world["fake"].now
    db.commit()
    assert look()["failed"] == 0                           # may still be in progress
    assert look(2)["failed"] == 1 and reservation(db, t).status is ReservationStatus.RELEASED
    assert entries(world["fake"]) == []


def test_other_worker_cannot_release_the_risk_of_an_unclear_order(db, world):
    world["fake"].silent_fills = True
    out = execute(db, world, signal(db, world))
    assert release_stale(db, datetime.now(UTC) + timedelta(hours=2), timedelta(minutes=5)) == 0
    assert reservation(db, db.get(Trade, out.trade_id)).status is ReservationStatus.RESERVED


def test_order_still_working_at_the_broker_keeps_its_risk(db, world, look):
    from tests.fake_mt5 import Order
    f = world["fake"]
    f.send_retcode = 10012
    t = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    f.working = [Order(5, ON.magic_number, f"ats:{t.id}", 1, 0)]
    look()
    assert look(30)["failed"] == 0 and audits(db, "order_unresolved") == 1
    look(31)
    assert audits(db, "order_unresolved") == 1             # alerted once
    f.working, f.order_history = [], [Order(5, ON.magic_number, f"ats:{t.id}", 5, 0)]
    assert look(32)["failed"] == 1                         # the broker says: rejected


def test_filled_and_stopped_out_before_it_was_seen(db, world, look):
    f = world["fake"]
    f.silent_fills = True
    t = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    f.close(next(iter(f.open_positions)), 2640.0, reason=4)
    assert look()["closed"] == 1
    assert t.status is TradeStatus.CLOSED and t.close_reason == "stop_loss"
    assert t.realized_pnl == D("-94.6") and t.fill_price == D("2650.4")


def test_position_that_appears_after_we_gave_up_is_protected_again(db, world, look):
    f = world["fake"]
    f.silent_fills = f.drop_sl = True
    t = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    hidden, deals, orders = dict(f.open_positions), f.deals, f.order_history
    f.open_positions, f.deals, f.order_history = {}, [], []
    look()
    look(5)
    assert t.status is TradeStatus.FAILED
    f.open_positions, f.deals, f.order_history = hidden, deals, orders
    assert look(20)["adopted"] == 1
    assert t.status is TradeStatus.OPEN and next(iter(f.open_positions.values())).sl == 2640.0
    res = reservation(db, t)
    assert res.status is ReservationStatus.ACTIVE and res.released_at is None
    assert audits(db, "late_position_adopted") == 1 and audits(db, "unknown_position") == 0
    assert look(21)["protected"] == 1


# ---- last look before sending ---------------------------------------------------------------
def test_emergency_stop_pressed_while_preparing(db, world):
    f, check = world["fake"], world["fake"].order_check

    def stop_then_check(req):
        db.execute(update(TradingControl).values(emergency_stop_active=True))
        return check(req)
    f.order_check = stop_then_check
    out = execute(db, world, signal(db, world))
    assert out.status == "rejected" and "trading was stopped" in out.message
    assert entries(f) == []
    assert reservation(db, db.get(Trade, out.trade_id)).status is ReservationStatus.RELEASED


def test_a_slow_terminal_means_no_order(db, world):
    f, check, clock = world["fake"], world["fake"].order_check, [0.0]

    def slow(req):
        clock[0] += 60
        return check(req)
    f.order_check = slow
    out = ExecutionEngine(ON, sleep=lambda s: None, clock=lambda: clock[0]).execute(
        db, signal(db, world), world["adapter"], f.now)
    assert out.status == "rejected" and "60 s passed" in out.message and entries(f) == []


@pytest.mark.parametrize("lag", [45, -45])
def test_stale_or_future_quote_blocks(db, world, lag):
    world["fake"].tick_lag_s = lag
    out = execute(db, world, signal(db, world))
    assert out.status == "rejected" and "quote_fresh" in out.message


# ---- positions that go missing ----------------------------------------------------------------
def test_failed_position_call_is_never_read_as_closed(db, world, look):
    t = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    world["fake"].positions_fail = True
    with pytest.raises(BrokerError):
        look()
    world["fake"].last_error = lambda: (-10004, "No IPC connection")
    for call in (lambda: world["adapter"].position(t.broker_position_ticket),
                 lambda: world["adapter"].find_position("XAUUSDm", None, "x")):
        with pytest.raises(BrokerError):
            call()
    assert t.status is TradeStatus.OPEN


def test_empty_position_list_does_not_close_an_open_trade(db, world, look):
    t = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    f = world["fake"]
    f.hide_positions = 1
    assert look()["missing"] == 1
    assert t.status is TradeStatus.OPEN and reservation(db, t).status is ReservationStatus.ACTIVE
    assert look(0.25)["protected"] == 1                    # back on the next look
    f.hide_positions = 10
    look(1)
    look(7)
    look(8)
    assert audits(db, "position_missing") == 1 and t.status is TradeStatus.OPEN
    look(62)
    assert t.status is TradeStatus.CLOSED and t.close_reason == "unknown"
    assert audits(db, "position_lost") == 1
    f.hide_positions = 0
    assert look(63)["adopted"] == 1 and t.status is TradeStatus.OPEN and t.closed_at is None


def test_reconnecting_restarts_the_missing_clock(db, world, look):
    world["fake"].send_retcode = 10012
    t = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    look()
    look.mon.reset()                                       # the terminal was away for an hour
    assert look(60)["failed"] == 0 and look(64)["failed"] == 1
    assert t.status is TradeStatus.FAILED


def test_position_reopened_by_the_broker_under_a_new_ticket(db, world, look):
    f = world["fake"]
    t = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    old = t.broker_position_ticket
    p = f.open_positions.pop(old)
    f.open_positions[999] = p._replace(ticket=999)         # same identifier
    assert look()["protected"] == 1 and t.broker_position_ticket == 999
    f.deals.append(f.deals[-1]._replace(
        ticket=1, entry=1, reason=4, price=2640.0, profit=-93.6))
    del f.open_positions[999]
    assert look(1)["closed"] == 1 and t.close_reason == "stop_loss"


def test_one_broken_trade_does_not_stop_protection_of_the_others(db, world, look):
    f = world["fake"]
    a = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    b = db.get(Trade, execute(db, world, signal(db, world, "US30m")).trade_id)
    assert a.status is b.status is TradeStatus.OPEN
    for tk in (a.broker_position_ticket, b.broker_position_ticket):
        f.open_positions[tk] = f.open_positions[tk]._replace(sl=0.0)
    modify = world["adapter"].modify_protection

    def flaky(ticket, sl, tp):
        if ticket == a.broker_position_ticket:
            raise BrokerError("hiccup")
        return modify(ticket, sl, tp)
    world["adapter"].modify_protection = flaky
    rep = look()
    assert rep["errors"] == 1 and rep["protected"] == 1
    assert f.open_positions[b.broker_position_ticket].sl == 2640.0
    look()
    assert audits(db, "trade_check_failed") == 1           # once, not every 15 s
    world["adapter"].modify_protection = modify
    assert look()["protected"] == 2


def test_close_all_continues_after_a_failure(db, world, look):
    from app.services import controls
    f = world["fake"]
    a = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    execute(db, world, signal(db, world, "US30m"))
    close, first = world["adapter"].close_position, a.broker_position_ticket

    def flaky(ticket, **kw):
        if ticket == first:
            raise BrokerError("no price")
        return close(ticket, **kw)
    world["adapter"].close_position = flaky
    controls.close_all(db, "tester", "test")
    look()
    assert list(f.open_positions) == [first]
    world["adapter"].close_position = close
    look()
    assert not f.open_positions


def test_trade_times_are_stored_in_utc(db, world, look):
    f = world["fake"]                                      # its server runs at UTC+2
    t = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    f.close(t.broker_position_ticket, 2640.0)
    look()
    for when in (t.opened_at, t.closed_at):
        assert when.replace(tzinfo=UTC) == f.now


# ---- one trade per setup --------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _other_strategies_may_trade(monkeypatch):
    """Only strict entry may really trade; these tests need a rival."""
    monkeypatch.setattr("app.risk.engine.why_not_tradable", lambda name: None)


def twin(db, w, strategy="second"):
    """A signal from another strategy for the same setup."""
    row = db.scalar(select(StrategySetting).where(StrategySetting.name == strategy))
    if row is None:
        row = StrategySetting(name=strategy, version=1, parameters={}, trade_management={})
        db.add_all([row, StrategyControl(name=strategy, trading_enabled=True)])
        db.flush()
    s = signal(db, w)
    s.strategy_setting_id, s.opportunity_key = row.id, SETUP
    db.flush()
    return s


def test_second_strategy_on_the_same_setup_is_superseded(db, world, look):
    f, first = world["fake"], signal(db, world)
    first.opportunity_key = SETUP
    t = db.get(Trade, execute(db, world, first).trade_id)
    f.close(t.broker_position_ticket, 2640.0)              # even after the first trade closed
    look()
    second = twin(db, world)
    out = execute(db, world, second)
    assert out.status == "rejected" and second.status is SignalStatus.SUPERSEDED
    assert f"trade {t.id} (mtf_price_action v1, signal {first.id})" in second.rejection_reason
    assert audits(db, "signal_superseded") == 1 and len(entries(f)) == 1


def test_refused_order_leaves_the_setup_free_but_an_unclear_one_does_not(
        db, world, look):
    f, first = world["fake"], signal(db, world)
    first.opportunity_key = SETUP
    f.send_retcode = 10006
    assert execute(db, world, first).status == "rejected"
    f.send_retcode = 10012
    second = twin(db, world)
    assert execute(db, world, second).status == "submitted"
    look()
    look(5)                                                # written off, but it may still appear
    third = twin(db, world, "third")
    f.send_retcode = 10009
    execute(db, world, third)
    assert third.status is SignalStatus.SUPERSEDED


def test_database_refuses_a_second_trade_for_a_setup(db, world):
    first = signal(db, world)
    first.opportunity_key = SETUP
    t = db.get(Trade, execute(db, world, first).trade_id)
    cols = {c.key: getattr(t, c.key) for c in Trade.__table__.columns
            if c.key not in ("id", "signal_id", "broker_position_ticket")}
    db.add(Trade(**cols))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_worker_stores_the_setup_identity():
    when = datetime(2026, 12, 9, 13, 45, tzinfo=UTC)
    assert opportunity_key("XAUUSDm", "BUY", "bos_retest", when) == SETUP


def test_signal_survives_a_failed_execution(db, world):
    """The worker saves the signal first, so a failure can't make it look new again."""
    w, sig = world["worker"], signal(db, world)
    db.commit()
    world["fake"].positions_fail = True
    w.settings, w.execution.s = ON, ON
    w._execute(db, sig)
    assert audits(db, "execution_failed") == 1
    assert db.scalar(select(func.count()).select_from(TradingSignal)) == 1
    assert db.scalar(select(func.count()).select_from(Trade)) == 0
    assert db.scalar(select(AuditEvent.signal_id).where(
        AuditEvent.action == "execution_failed")) == sig.id


# ---- broker-side stop ---------------------------------------------------------------------
def test_stop_is_not_called_verified_while_the_position_is_invisible(db, world, look):
    f = world["fake"]
    t = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    tk = t.broker_position_ticket
    f.open_positions[tk] = f.open_positions[tk]._replace(sl=0.0)
    position, f.reject_modify = world["adapter"].position, True
    world["adapter"].position = lambda ticket: None        # re-attach can't be confirmed
    f.close_fails = True
    assert look()["unprotected"] == 1 and t.status is TradeStatus.UNPROTECTED
    world["adapter"].position, f.reject_modify, f.close_fails = position, False, False
    assert look()["protected"] == 1
    assert t.status is TradeStatus.OPEN and f.open_positions[tk].sl == 2640.0


def test_unprotected_trade_is_open_again_once_the_broker_shows_its_stop(
        db, world, look):
    f = world["fake"]
    f.drop_sl = f.reject_modify = f.close_fails = True
    t = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    assert t.status is TradeStatus.UNPROTECTED
    tk = t.broker_position_ticket
    f.open_positions[tk] = f.open_positions[tk]._replace(sl=2640.0)     # set by hand
    look()
    assert t.status is TradeStatus.OPEN and t.stop_verified_at


def test_stop_is_restored_after_a_worker_restart(db, world):
    f = world["fake"]
    t = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    tk = t.broker_position_ticket
    f.open_positions[tk] = f.open_positions[tk]._replace(sl=0.0)
    rep = TradeMonitor(ON).run(db, world["acc"].id, world["adapter"], f.now)   # a new process
    assert rep["protected"] == 1 and f.open_positions[tk].sl == 2640.0
