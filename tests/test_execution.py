"""Execution and trade monitoring against the simulated broker (FakeBroker).

Same numbers as the risk tests: BUY gold at the ask 2650.40, stop 2640, target 2680,
equity 10,012.50 -> 0.09 lots risking 93.60.
"""

from datetime import timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import func, select, update

from app.brokers.mt5_adapter import MT5Adapter
from app.core.config import Settings
from app.domain import (
    BrokerCode,
    Direction,
    ReservationStatus,
    SignalStatus,
    TradeEventType,
    TradeStatus,
)
from app.execution.engine import ExecutionEngine
from app.execution.monitor import TradeMonitor
from app.models import (
    AuditEvent,
    RiskReservation,
    StrategySetting,
    Trade,
    TradeEvent,
    TradingAccount,
)
from app.services import controls
from tests.fake_mt5 import FakeBroker
from tests.test_risk_engine import go_live, signal
from tests.test_worker import make_worker

ON = Settings(_env_file=None, trading_enabled=True, order_verify_delay_s=0)


@pytest.fixture()
def world(db):
    fake = FakeBroker()
    w = make_worker(BrokerCode.EXNESS, fake)
    w.tick()
    acc = db.scalar(select(TradingAccount))
    adapter = MT5Adapter(fake, "x", clock=lambda: fake.now.timestamp())
    adapter.connect()
    go_live(db)
    return {"fake": fake, "acc": acc, "adapter": adapter, "worker": w, "n": 0}


def execute(db, w, sig, settings=ON):
    return ExecutionEngine(settings, sleep=lambda s: None).execute(db, sig, w["adapter"],
                                                                   w["fake"].now)


def monitor(db, w, settings=ON, later=timedelta(0)):
    rep = TradeMonitor(settings).run(db, w["acc"].id, w["adapter"], w["fake"].now + later)
    db.commit()
    return rep


def events(db, trade_id):
    return [e.event_type for e in db.scalars(
        select(TradeEvent).where(TradeEvent.trade_id == trade_id).order_by(TradeEvent.id))]


def audits(db, action):
    db.flush()
    return db.scalar(select(func.count()).select_from(AuditEvent)
                     .where(AuditEvent.action == action))


# ---- the normal path ---------------------------------------------------------------------
def test_order_opens_with_verified_stop(db, world):
    sig = signal(db, world)
    out = execute(db, world, sig)
    assert out.status == "open"
    t = db.get(Trade, out.trade_id)
    assert t.status is TradeStatus.OPEN and t.stop_verified_at is not None
    assert (t.volume, t.stop_loss, t.take_profit) == (D("0.09"), D("2640"), D("2680"))
    assert t.broker_position_ticket and t.fill_price == D("2650.4")
    assert events(db, t.id) == [TradeEventType.ORDER_SENDING, TradeEventType.ORDER_SUBMITTED,
                                TradeEventType.FILLED, TradeEventType.STOP_VERIFIED]
    req = world["fake"].sent[-1]
    assert req["sl"] == 2640.0 and req["tp"] == 2680.0 and req["comment"] == f"ats:{t.id}"
    res = db.scalar(select(RiskReservation).where(RiskReservation.signal_id == sig.id))
    assert res.status is ReservationStatus.ACTIVE and res.trade_id == t.id
    assert db.get(type(sig), sig.id).status is SignalStatus.EXECUTED


def test_nothing_is_sent_without_the_env_key(db, world):
    out = execute(db, world, signal(db, world), Settings(_env_file=None))
    assert out.status == "skipped" and "order_send" not in world["fake"].calls


def test_risk_rejection_sends_nothing(db, world):
    controls.emergency_stop(db, "tester", "test")
    sig = signal(db, world)
    out = execute(db, world, sig)
    assert out.status == "rejected" and "controls" in out.message
    assert "order_send" not in world["fake"].calls
    assert sig.status is SignalStatus.REJECTED


def test_one_position_per_symbol(db, world):
    assert execute(db, world, signal(db, world)).status == "open"
    out = execute(db, world, signal(db, world))
    assert out.status == "rejected" and "already open" in out.message


# ---- broker refusals ---------------------------------------------------------------------
@pytest.mark.parametrize("knob,value,where", [("check_retcode", 10019, "pre-check"),
                                              ("send_retcode", 10016, "broker rejected")])
def test_broker_refusal_releases_risk(db, world, knob, value, where):
    setattr(world["fake"], knob, value)
    sig = signal(db, world)
    out = execute(db, world, sig)
    assert out.status == "rejected" and where in out.message
    t = db.get(Trade, out.trade_id)
    assert t.status is TradeStatus.REJECTED and not world["fake"].open_positions
    res = db.scalar(select(RiskReservation).where(RiskReservation.signal_id == sig.id))
    assert res.status is ReservationStatus.RELEASED


def test_timeout_is_reconciled_by_the_monitor(db, world):
    world["fake"].send_retcode = 10012                     # no clear answer
    out = execute(db, world, signal(db, world))
    assert out.status == "submitted"
    t = db.get(Trade, out.trade_id)
    assert t.status is TradeStatus.SUBMITTED
    mon = TradeMonitor(ON)                                 # the worker keeps one monitor

    def look(minutes):
        return mon.run(db, world["acc"].id, world["adapter"],
                       world["fake"].now + timedelta(minutes=minutes))
    assert look(0)["failed"] == 0                          # too early to give up
    assert look(2)["failed"] == 0
    assert look(3)["failed"] == 1
    db.refresh(t)
    assert t.status is TradeStatus.FAILED
    assert db.scalar(select(RiskReservation.status).where(
        RiskReservation.signal_id == t.signal_id)) is ReservationStatus.RELEASED


def test_position_seen_late_is_adopted(db, world):
    world["fake"].hide_positions = 10                      # longer than the verify loop
    out = execute(db, world, signal(db, world))
    assert out.status == "submitted"
    world["fake"].hide_positions = 0
    assert monitor(db, world)["adopted"] == 1
    assert db.get(Trade, out.trade_id).status is TradeStatus.OPEN


# ---- protection ----------------------------------------------------------------------------
def test_missing_stop_is_reattached(db, world):
    world["fake"].drop_sl = True                           # broker ignored our stop
    out = execute(db, world, signal(db, world))
    assert out.status == "open"
    t = db.get(Trade, out.trade_id)
    assert TradeEventType.SL_MODIFIED in events(db, t.id)
    pos = world["fake"].open_positions[t.broker_position_ticket]
    assert pos.sl == 2640.0
    assert audits(db, "stop_missing") == 1


def test_unprotectable_position_is_closed(db, world):
    world["fake"].drop_sl = True
    world["fake"].reject_modify = True
    sig = signal(db, world)
    out = execute(db, world, sig)
    assert out.status == "unprotected"
    t = db.get(Trade, out.trade_id)
    assert not world["fake"].open_positions                # emergency close went through
    assert TradeEventType.EMERGENCY_CLOSE in events(db, t.id)
    assert audits(db, "emergency_close") == 1
    monitor(db, world)
    db.refresh(t)
    assert t.status is TradeStatus.CLOSED and t.close_reason == "emergency"
    assert db.scalar(select(RiskReservation.status).where(
        RiskReservation.signal_id == sig.id)) is ReservationStatus.RELEASED


def test_failed_emergency_close_keeps_trying(db, world):
    f = world["fake"]
    f.drop_sl, f.reject_modify, f.close_fails = True, True, True
    out = execute(db, world, signal(db, world))
    t = db.get(Trade, out.trade_id)
    assert t.status is TradeStatus.UNPROTECTED and f.open_positions
    f.close_fails = False                                  # broker recovers
    monitor(db, world)
    assert not f.open_positions                            # the monitor closed it


def test_monitor_restores_a_removed_or_loosened_stop(db, world):
    out = execute(db, world, signal(db, world))
    t = db.get(Trade, out.trade_id)
    f, tk = world["fake"], t.broker_position_ticket
    f.open_positions[tk] = f.open_positions[tk]._replace(sl=0.0)        # someone removed it
    monitor(db, world)
    assert f.open_positions[tk].sl == 2640.0
    f.open_positions[tk] = f.open_positions[tk]._replace(sl=2630.0)     # loosened
    monitor(db, world)
    assert f.open_positions[tk].sl == 2640.0
    f.open_positions[tk] = f.open_positions[tk]._replace(sl=2645.0)     # tightened: accepted
    monitor(db, world)
    db.refresh(t)
    assert f.open_positions[tk].sl == 2645.0 and t.stop_loss == D("2645.0")


# ---- closes, P/L ------------------------------------------------------------------------
def test_stop_loss_close_is_recorded_with_pnl(db, world):
    sig = signal(db, world)
    t = db.get(Trade, execute(db, world, sig).trade_id)
    world["fake"].close(t.broker_position_ticket, 2640.0, reason=4)
    assert monitor(db, world)["closed"] == 1
    db.refresh(t)
    assert t.status is TradeStatus.CLOSED and t.close_reason == "stop_loss"
    assert t.realized_pnl == D("-94.6")                    # -93.60 + 2 x -0.50 commission
    assert t.r_multiple == D("-1.01") and t.close_price == D("2640.0")
    assert db.scalar(select(RiskReservation.status).where(
        RiskReservation.signal_id == sig.id)) is ReservationStatus.RELEASED


def test_take_profit_close(db, world):
    t = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    world["fake"].close(t.broker_position_ticket, 2680.0, reason=5)
    monitor(db, world)
    db.refresh(t)
    assert t.close_reason == "take_profit" and t.realized_pnl > 0 and t.r_multiple > D("2.8")


# ---- management ---------------------------------------------------------------------------
def test_break_even_moves_stop_to_entry_once(db, world):
    db.execute(update(StrategySetting).values(trade_management={
        "break_even": {"enabled": True, "trigger_r": 1.0, "offset_points": 0}}))
    t = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    f = world["fake"]
    f.bid, f.ask = 2655.0, 2655.3                          # +0.44R: not yet
    monitor(db, world)
    assert f.open_positions[t.broker_position_ticket].sl == 2640.0
    f.bid, f.ask = 2661.0, 2661.3                          # +1.02R
    monitor(db, world)
    db.refresh(t)
    assert f.open_positions[t.broker_position_ticket].sl == 2650.4
    assert t.stop_loss == D("2650.40") and TradeEventType.BREAK_EVEN in events(db, t.id)
    f.bid, f.ask = 2650.0, 2650.3                          # price falls back: stop stays
    monitor(db, world)
    assert f.open_positions[t.broker_position_ticket].sl == 2650.4


# ---- reconciliation and operator actions --------------------------------------------------
def test_unknown_position_is_reported_not_touched(db, world):
    f = world["fake"]
    f.order_send({"action": 1, "symbol": "US30m", "volume": 1.0, "type": 0, "price": 2650.4,
                  "sl": 0.0, "magic": ON.magic_number, "comment": "manual"})
    mon = TradeMonitor(ON)                                 # the worker keeps one monitor
    assert mon.run(db, world["acc"].id, world["adapter"], world["fake"].now)["unknown"] == 1
    assert len(f.open_positions) == 1                      # left alone
    assert mon.run(db, world["acc"].id, world["adapter"], world["fake"].now)["unknown"] == 0
    db.flush()
    assert audits(db, "unknown_position") == 1


def test_close_all(db, world):
    t = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    controls.close_all(db, "tester", "test")
    monitor(db, world)
    assert not world["fake"].open_positions
    monitor(db, world)
    db.refresh(t)
    assert t.status is TradeStatus.CLOSED and t.close_reason == "close_all"
    ctl = controls.get_controls(db)
    assert ctl.emergency_stop_active and not ctl.auto_trading_enabled
    controls.reset_emergency_stop(db, "tester")
    assert controls.get_controls(db).close_all_requested_at is None


def test_worker_routes_signals_by_the_two_keys(db, world):
    w = world["worker"]
    assert not w._execution_allowed(db)                    # .env key off in tests
    w.settings = ON
    controls.get_controls(db).auto_trading_enabled = True
    assert w._execution_allowed(db)
    controls.emergency_stop(db, "tester", "x")
    assert not w._execution_allowed(db)


def test_worker_monitor_failure_is_critical_not_fatal(db, world):
    w = world["worker"]

    def boom(*a, **k):
        raise RuntimeError("terminal hiccup")
    world["fake"].positions_get = boom
    w._protect(db)
    assert audits(db, "monitor_failed") == 1


def test_per_account_and_instrument_switches(db, client, world):
    acc = world["acc"]
    db.commit()                                            # let the API's session write
    r = client.put(f"/accounts/{acc.id}/trading", json={"enabled": False}).json()
    assert r["trading_enabled"] is False
    r = client.put(f"/accounts/{acc.id}/symbols/XAUUSD/trading", json={"enabled": False}).json()
    assert r["symbol"] == "XAUUSDm" and r["trading_enabled"] is False
    db.expire_all()
    out = execute(db, world, signal(db, world))
    assert out.status == "rejected" and "disabled" in out.message
    assert audits(db, "account_trading_off") == 1 and audits(db, "symbol_trading_off") == 1


def test_algo_trading_off_is_caught_before_any_order(db, world):
    world["fake"].algo_trading = False
    sig = signal(db, world)
    out = execute(db, world, sig)
    assert out.status == "rejected" and "Algo Trading is switched off" in out.message
    assert "order_send" not in world["fake"].calls and "order_check" not in world["fake"].calls
    # the worker warns once when it flips off, and once when it comes back
    w, fake = world["worker"], world["fake"]
    step = timedelta(seconds=w.settings.worker_heartbeat_s)     # one full cycle each
    for _ in range(2):
        fake.now += step
        w.tick()
    fake.algo_trading = True
    fake.now += step
    w.tick()
    assert audits(db, "algo_trading_off") == 1 and audits(db, "algo_trading_on") == 1


def test_sell_execution_mirrors(db, world):
    sig = signal(db, world, direction=Direction.SELL, entry="2650.10", stop="2660", tp="2620")
    out = execute(db, world, sig)
    assert out.status == "open"
    t = db.get(Trade, out.trade_id)
    assert t.fill_price == D("2650.1") and world["fake"].sent[-1]["type"] == 1
