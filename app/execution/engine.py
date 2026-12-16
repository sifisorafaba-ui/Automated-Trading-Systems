"""(8) Trade Execution Engine.

execute(signal) runs the specification's order workflow:

 1. duplicate checks: no trade for this signal; no open position of ours on this symbol; no
    position with our magic number that this database doesn't know (a second copy of the system
    trading the same account)
 2. risk engine in ENFORCE mode: every gate (including: has this setup been traded already,
    by any strategy?) + volume + atomic risk reservation
 3. trade row saved as PENDING, with the reservation linked to it. PENDING = never sent.
 4. broker pre-check (order_check)
 5. last look: too slow since the price was checked, or an emergency stop? Then nothing is sent.
    Otherwise SUBMITTED and an ORDER_SENDING event are committed BEFORE the broker is contacted,
    so a crash or a frozen terminal at any later point leaves a trade the monitor looks for.
    Then one market order with the stop-loss and take-profit IN the request (order_send).
 6. read the actual position back from the broker (identifier, else our comment)
 7. verify the broker-side stop (re-attach, else emergency close: see protection.py)
 8. OPEN + reservation ACTIVE + signal EXECUTED; every step is a trade_event with the raw
    broker request/response

An order is sent at most once. Any outcome that is not a success or a known refusal (timeout,
no answer, unknown code, an exception, filled but not yet visible) leaves the trade SUBMITTED
with its reservation held; the trade monitor finds out what happened (monitor.py). The trade id
in the order comment ("ats:<id>") is the key that links an order to its trade.
"""

import re
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.brokers.interfaces import OrderPlacementDisabled, OrderRequest
from app.core.config import Settings
from app.domain import (
    AuditCategory,
    Direction,
    Severity,
    SignalStatus,
    TradeEventType,
    TradeStatus,
)
from app.execution.protection import ensure_protection, event
from app.market_data.servertime import rule_for, server_to_utc
from app.models import (
    BrokerSymbol,
    RiskReservation,
    Trade,
    TradingAccount,
    TradingControl,
    TradingSignal,
)
from app.risk.engine import RiskEngine, activate, active_limits, release, strategy_off
from app.services.reporting import audit


@dataclass(frozen=True)
class ExecutionOutcome:
    trade_id: int | None
    status: str      # skipped | rejected | submitted | open | unprotected | failed
    message: str


def comment_for(trade_id: int) -> str:
    return f"ats:{trade_id}"


def deviation_points(bs: BrokerSymbol, limits, spread_points: int) -> int:
    """Allowed slippage: configured maximum, else 3x the current spread (at least 10)."""
    configured = bs.max_slippage_points or (limits.max_slippage_points if limits else None)
    return int(configured) if configured else max(10, 3 * spread_points)


class Stages:
    """Milliseconds spent in each step of one order, kept on the trade."""

    def __init__(self, clock=time.monotonic):
        self.clock, self.ms = clock, {}
        self.last = self.started = clock()

    def done(self, name: str) -> None:
        now = self.clock()
        self.ms[name] = round((now - self.last) * 1000, 1)
        self.last = now


def broker_time_utc(db: Session, account_id: int, server_time: datetime) -> datetime:
    """MT5 gives position and deal times in broker server time."""
    acc = db.get(TradingAccount, account_id)
    if acc is None or acc.server_utc_offset_min is None:
        return server_time
    return server_to_utc(server_time, acc.server_utc_offset_min, rule_for(acc.broker))


def is_known(db: Session, account_id: int, pos) -> bool:
    """Does one of our own trades on this account explain this position?"""
    refs = [x for x in (pos.ticket, pos.identifier) if x]
    if db.scalar(select(Trade.id).where(Trade.account_id == account_id, or_(
            Trade.broker_position_ticket.in_(refs), Trade.broker_order_ticket.in_(refs)))):
        return True
    m = re.fullmatch(r"ats:(\d+)", pos.comment or "")
    t = db.get(Trade, int(m[1])) if m else None       # sent, but its ticket never reached us
    return (t is not None and t.account_id == account_id and t.direction is pos.direction
            and t.broker_position_ticket is None)


class ExecutionEngine:
    def __init__(self, settings: Settings, risk: RiskEngine | None = None, sleep=time.sleep,
                 clock=time.monotonic):
        self.s = settings
        self.risk = risk or RiskEngine(settings)
        self.sleep = sleep
        self.clock = clock

    def execute(self, db: Session, signal: TradingSignal, adapter, now: datetime,
                source: str = "execution") -> ExecutionOutcome:
        if not self.s.trading_enabled:
            return ExecutionOutcome(None, "skipped", "TRADING_ENABLED is false in .env")
        account = db.get(TradingAccount, signal.account_id)
        bs = db.get(BrokerSymbol, signal.broker_symbol_id)

        # 1. duplicates
        stages = Stages(self.clock)
        if db.scalar(select(Trade.id).where(Trade.account_id == account.id,
                                            Trade.signal_id == signal.id)):
            return ExecutionOutcome(None, "skipped", "signal already has a trade")
        ours = adapter.positions(self.s.magic_number)
        if foreign := [p for p in ours if not is_known(db, account.id, p)]:
            audit(db, AuditCategory.EXECUTION, source, "second_copy_suspected",
                  f"Position {foreign[0].ticket} {foreign[0].symbol} carries our magic number but "
                  f"is not in this database. Is the bot also running on another computer?",
                  Severity.CRITICAL, account_id=account.id, signal_id=signal.id)
            return self._reject(db, signal, None, f"unknown position {foreign[0].ticket}: the bot "
                                "may be running on another computer", source)
        theirs = [p for p in ours if p.symbol == bs.symbol]
        if theirs:
            return self._reject(db, signal, None, f"position already open at the broker "
                                                  f"(ticket {theirs[0].ticket})", source)

        stages.done("duplicate_check")

        # 2. risk (enforce) -> reservation
        priced_at = self.clock()                 # the risk engine reads the price next
        decision = self.risk.evaluate(db, signal, adapter, "enforce", now)
        stages.done("risk")
        if not decision.approved:
            if decision.rejected_by == "arbitration":
                return self._reject(db, signal, None, f"superseded: {decision.reason}", source,
                                    SignalStatus.SUPERSEDED)
            return self._reject(db, signal, None,
                                f"risk: {decision.rejected_by}: {decision.reason}", source)
        reservation = db.get(RiskReservation, decision.reservation_id)

        # 3. trade row first. The transaction holds the risk lock until the commit below, so the
        # terminal is not called in between: the price is the one the risk engine just checked.
        price = Decimal(str(decision.checks["price_vs_levels"]["live_entry"]))
        spread_pts = int(decision.checks["spread"]["spread_points"])
        trade = Trade(
            account_id=account.id, broker_id=account.broker_id,
            instrument_id=signal.instrument_id, broker_symbol_id=bs.id, signal_id=signal.id,
            opportunity_key=signal.opportunity_key,
            strategy_setting_id=signal.strategy_setting_id, direction=signal.direction,
            volume=decision.volume, requested_price=price, stop_loss=signal.stop_loss,
            initial_stop_loss=signal.stop_loss, take_profit=signal.take_profit,
            status=TradeStatus.PENDING, magic_number=self.s.magic_number,
            planned_risk_amount=decision.risk_amount,
            planned_risk_pct=decision.risk_pct_of_equity,
            management_state={"reservation_id": reservation.id})
        db.add(trade)
        db.flush()
        reservation.trade_id = trade.id          # from now on only the trade can release it
        db.commit()
        stages.done("save")

        req = OrderRequest(symbol=bs.symbol, direction=signal.direction, volume=decision.volume,
                           price=price, stop_loss=signal.stop_loss,
                           take_profit=signal.take_profit,
                           max_slippage_points=deviation_points(bs, active_limits(db, account.id),
                                                                spread_pts),
                           magic_number=self.s.magic_number, comment=comment_for(trade.id))

        # 4. broker pre-check
        check = adapter.check_order(req)
        stages.done("broker_check")
        if not check.accepted:
            event(db, trade, TradeEventType.ORDER_REJECTED, broker_retcode=check.retcode,
                  broker_comment=(check.comment or "")[:200],
                  payload={"stage": "order_check", **check.raw})
            return self._fail(db, trade, signal, reservation, TradeStatus.REJECTED,
                              f"broker pre-check: {check.retcode} {check.comment}", source, now)

        # 5. last look, then send once
        waited = self.clock() - priced_at
        if waited > self.s.order_max_prepare_s:
            return self._fail(db, trade, signal, reservation, TradeStatus.REJECTED,
                              f"not sent: {waited:.0f} s passed since the price was checked, max "
                              f"{self.s.order_max_prepare_s:.0f} s", source, now)
        stop = db.execute(select(TradingControl.emergency_stop_active,
                                 TradingControl.auto_trading_enabled)).first()
        if (stop is None or stop.emergency_stop_active or not stop.auto_trading_enabled
                or strategy_off(db, signal.strategy_setting_id)):
            return self._fail(db, trade, signal, reservation, TradeStatus.REJECTED,
                              "not sent: trading was stopped while the order was prepared",
                              source, now)
        trade.status = TradeStatus.SUBMITTED
        event(db, trade, TradeEventType.ORDER_SENDING, price=price, volume=req.volume,
              payload={"key": req.comment, "deviation_points": req.max_slippage_points,
                       "stop_loss": str(req.stop_loss), "take_profit": str(req.take_profit)})
        db.commit()
        stages.done("last_look")
        try:
            res = adapter.send_order(req)
        except OrderPlacementDisabled as exc:    # the adapter refused before contacting anyone
            return self._fail(db, trade, signal, reservation, TradeStatus.REJECTED,
                              f"not sent: {exc}", source, now)
        except Exception as exc:
            return self._unclear(db, trade, f"{type(exc).__name__}: {exc}", source)
        stages.done("send")
        event(db, trade, TradeEventType.ORDER_SUBMITTED, broker_retcode=res.retcode,
              broker_comment=(res.comment or "")[:200], price=price, volume=req.volume,
              payload=res.raw)
        trade.broker_order_ticket = res.order_ticket
        if not res.accepted:
            if res.ambiguous:
                return self._unclear(db, trade, f"{res.retcode} {res.comment}", source)
            event(db, trade, TradeEventType.ORDER_REJECTED, broker_retcode=res.retcode,
                  broker_comment=(res.comment or "")[:200], payload={"stage": "order_send"})
            return self._fail(db, trade, signal, reservation, TradeStatus.REJECTED,
                              f"broker rejected: {res.retcode} {res.comment}", source, now)
        db.commit()                              # keep the order ticket whatever happens next

        # 6. find the actual position
        pos = None
        for _ in range(self.s.order_verify_attempts):
            pos = adapter.find_position(bs.symbol, res.order_ticket, comment_for(trade.id))
            if pos:
                break
            self.sleep(self.s.order_verify_delay_s)
        stages.done("find_position")
        if pos is None:
            trade.management_state = {**trade.management_state, "stage_ms": stages.ms}
            audit(db, AuditCategory.EXECUTION, source, "position_not_visible",
                  f"Trade {trade.id}: order {res.order_ticket} accepted but no position seen "
                  f"yet; the monitor will reconcile", Severity.WARNING,
                  account_id=account.id, trade_id=trade.id)
            db.commit()
            return ExecutionOutcome(trade.id, "submitted", "position not visible yet")

        # 7. adopt + verify protection
        status = adopt_position(db, trade, pos, adapter, bs, now, source, self.s.magic_number)
        stages.done("verify_stop")
        trade.management_state = {**trade.management_state, "stage_ms": stages.ms}
        db.commit()
        return ExecutionOutcome(trade.id, status, f"ticket {pos.ticket}")

    # ---- outcomes -----------------------------------------------------------------------
    @staticmethod
    def _unclear(db, trade, answer, source) -> ExecutionOutcome:
        audit(db, AuditCategory.EXECUTION, source, "order_ambiguous",
              f"Trade {trade.id}: no clear broker answer ({answer}); it will not be sent "
              f"again, the monitor finds out what happened", Severity.WARNING,
              account_id=trade.account_id, trade_id=trade.id, signal_id=trade.signal_id)
        db.commit()
        return ExecutionOutcome(trade.id, "submitted", "awaiting reconciliation")

    @staticmethod
    def _reject(db, signal, trade, reason, source,
                status=SignalStatus.REJECTED) -> ExecutionOutcome:
        signal.status = status
        signal.rejection_reason = reason[:200]
        audit(db, AuditCategory.EXECUTION, source,
              "signal_superseded" if status is SignalStatus.SUPERSEDED else "execution_rejected",
              f"Signal {signal.id}: {reason}", Severity.WARNING,
              account_id=signal.account_id, signal_id=signal.id)
        db.commit()
        return ExecutionOutcome(trade.id if trade else None, "rejected", reason)

    def _fail(self, db, trade, signal, reservation, status, reason, source, now):
        trade.status = status
        release(db, reservation.id, reason, now)
        return self._reject(db, signal, trade, reason, source)


def adopt_position(db: Session, trade: Trade, pos, adapter, bs: BrokerSymbol, now: datetime,
                   source: str, magic: int) -> str:
    """Record the broker's position on the trade, verify its stop, open or escalate."""
    trade.broker_position_ticket = pos.ticket
    trade.fill_price = pos.open_price
    trade.opened_at = broker_time_utc(db, trade.account_id, pos.opened_at)
    trade.management_state = {**(trade.management_state or {}),
                              "position_id": pos.identifier or pos.ticket}
    partial = pos.volume < trade.volume
    event(db, trade, TradeEventType.PARTIAL_FILL if partial else TradeEventType.FILLED,
          price=pos.open_price, volume=pos.volume,
          payload={"requested_volume": str(trade.volume),
                   "slippage": str(pos.open_price - trade.requested_price)})
    trade.volume = pos.volume
    gapped = (trade.direction is Direction.BUY and pos.open_price <= trade.stop_loss) or (
        trade.direction is Direction.SELL and pos.open_price >= trade.stop_loss)
    if gapped:
        trade.stop_verified_at = None
    # Filled at or beyond the stop (a gap): close it, whatever stop the broker shows.
    protected = ensure_protection(db, trade, pos, adapter, bs.digits, now, source, magic,
                                  must_close=gapped)
    reservation_id = (trade.management_state or {}).get("reservation_id")
    if protected:
        trade.status = TradeStatus.OPEN
        if reservation_id:
            activate(db, reservation_id, trade.id)
        signal = db.get(TradingSignal, trade.signal_id) if trade.signal_id else None
        if signal is not None:
            signal.status = SignalStatus.EXECUTED
        audit(db, AuditCategory.EXECUTION, source, "trade_opened",
              f"{trade.direction.value} {trade.volume} {bs.symbol} at {trade.fill_price}, "
              f"stop {trade.stop_loss} verified, target {trade.take_profit}",
              account_id=trade.account_id, trade_id=trade.id, signal_id=trade.signal_id)
        return "open"
    if reservation_id:
        activate(db, reservation_id, trade.id)   # risk stays held until the position is gone
    return "unprotected"
