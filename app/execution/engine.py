"""(8) Trade Execution Engine.

execute(signal) runs the specification's order workflow:

 1. duplicate checks: no trade for this signal; no open position of ours on this symbol
 2. risk engine in ENFORCE mode: every gate + volume + atomic risk reservation
 3. trade row saved as PENDING before anything is sent (crash-safe, reconcilable)
 4. broker pre-check (order_check)
 5. market order with the stop-loss and take-profit IN the request (order_send)
 6. read the actual position back from the broker (identifier, else our comment)
 7. verify the broker-side stop (re-attach, else emergency close: see protection.py)
 8. OPEN + reservation ACTIVE + signal EXECUTED; every step is a trade_event with the raw
    broker request/response

Ambiguous outcomes (no response, timeout, filled but not yet visible) leave the trade
SUBMITTED with its reservation held; the trade monitor resolves it on its next cycle.
"""

import dataclasses
import time
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.brokers.interfaces import OrderRequest
from app.core.config import Settings
from app.domain import (
    AuditCategory,
    Direction,
    Severity,
    SignalStatus,
    TradeEventType,
    TradeStatus,
)
from app.execution.protection import ensure_protection, event, point
from app.models import BrokerSymbol, RiskReservation, Trade, TradingAccount, TradingSignal
from app.risk.engine import RiskEngine, activate, active_limits, release
from app.services.reporting import audit

AMBIGUOUS_RETCODES = {10012}   # timeout: the order may or may not exist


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


class ExecutionEngine:
    def __init__(self, settings: Settings, risk: RiskEngine | None = None, sleep=time.sleep):
        self.s = settings
        self.risk = risk or RiskEngine(settings)
        self.sleep = sleep

    def execute(self, db: Session, signal: TradingSignal, adapter, now: datetime,
                source: str = "execution") -> ExecutionOutcome:
        if not self.s.trading_enabled:
            return ExecutionOutcome(None, "skipped", "TRADING_ENABLED is false in .env")
        account = db.get(TradingAccount, signal.account_id)
        bs = db.get(BrokerSymbol, signal.broker_symbol_id)

        # 1. duplicates
        if db.scalar(select(Trade.id).where(Trade.account_id == account.id,
                                            Trade.signal_id == signal.id)):
            return ExecutionOutcome(None, "skipped", "signal already has a trade")
        theirs = [p for p in adapter.positions(self.s.magic_number) if p.symbol == bs.symbol]
        if theirs:
            return self._reject(db, signal, None, f"position already open at the broker "
                                                  f"(ticket {theirs[0].ticket})", source)

        # 2. risk (enforce) -> reservation
        decision = self.risk.evaluate(db, signal, adapter, "enforce", now)
        if not decision.approved:
            return self._reject(db, signal, None,
                                f"risk: {decision.rejected_by}: {decision.reason}", source)
        reservation = db.get(RiskReservation, decision.reservation_id)

        # 3. trade row first
        quote = adapter.quote(bs.symbol)
        buy = signal.direction is Direction.BUY
        price = quote.ask if buy else quote.bid
        trade = Trade(
            account_id=account.id, broker_id=account.broker_id,
            instrument_id=signal.instrument_id, broker_symbol_id=bs.id, signal_id=signal.id,
            strategy_setting_id=signal.strategy_setting_id, direction=signal.direction,
            volume=decision.volume, requested_price=price, stop_loss=signal.stop_loss,
            initial_stop_loss=signal.stop_loss, take_profit=signal.take_profit,
            status=TradeStatus.PENDING, magic_number=self.s.magic_number,
            planned_risk_amount=decision.risk_amount,
            planned_risk_pct=decision.risk_pct_of_equity,
            management_state={"reservation_id": reservation.id})
        db.add(trade)
        db.flush()
        db.commit()

        spread_pts = int(((quote.ask - quote.bid) / point(bs.digits)).to_integral_value())
        req = OrderRequest(symbol=bs.symbol, direction=signal.direction, volume=decision.volume,
                           price=price, stop_loss=signal.stop_loss,
                           take_profit=signal.take_profit,
                           max_slippage_points=deviation_points(bs, active_limits(db),
                                                                spread_pts),
                           magic_number=self.s.magic_number, comment=comment_for(trade.id))

        # 4. broker pre-check
        check = adapter.check_order(req)
        if not check.accepted:
            event(db, trade, TradeEventType.ORDER_REJECTED, broker_retcode=check.retcode,
                  broker_comment=(check.comment or "")[:200],
                  payload={"stage": "order_check", **check.raw})
            return self._fail(db, trade, signal, reservation, TradeStatus.REJECTED,
                              f"broker pre-check: {check.retcode} {check.comment}", source, now)

        # 5. send
        res = adapter.send_order(req)
        event(db, trade, TradeEventType.ORDER_SUBMITTED, broker_retcode=res.retcode,
              broker_comment=(res.comment or "")[:200], price=price, volume=req.volume,
              payload=res.raw)
        trade.broker_order_ticket = res.order_ticket
        if not res.accepted:
            if res.retcode in AMBIGUOUS_RETCODES or res.retcode < 0:
                trade.status = TradeStatus.SUBMITTED
                db.commit()
                audit(db, AuditCategory.EXECUTION, source, "order_ambiguous",
                      f"Trade {trade.id}: no clear broker answer ({res.retcode} {res.comment}); "
                      f"the monitor will reconcile", Severity.WARNING,
                      account_id=account.id, trade_id=trade.id, signal_id=signal.id)
                db.commit()
                return ExecutionOutcome(trade.id, "submitted", "awaiting reconciliation")
            event(db, trade, TradeEventType.ORDER_REJECTED, broker_retcode=res.retcode,
                  broker_comment=(res.comment or "")[:200], payload={"stage": "order_send"})
            return self._fail(db, trade, signal, reservation, TradeStatus.REJECTED,
                              f"broker rejected: {res.retcode} {res.comment}", source, now)
        trade.status = TradeStatus.SUBMITTED
        db.commit()

        # 6. find the actual position
        pos = None
        for _ in range(self.s.order_verify_attempts):
            pos = adapter.find_position(bs.symbol, res.order_ticket, comment_for(trade.id))
            if pos:
                break
            self.sleep(self.s.order_verify_delay_s)
        if pos is None:
            audit(db, AuditCategory.EXECUTION, source, "position_not_visible",
                  f"Trade {trade.id}: order {res.order_ticket} accepted but no position seen "
                  f"yet; the monitor will reconcile", Severity.WARNING,
                  account_id=account.id, trade_id=trade.id)
            db.commit()
            return ExecutionOutcome(trade.id, "submitted", "position not visible yet")

        # 7. adopt + verify protection
        status = adopt_position(db, trade, pos, adapter, bs, now, source, self.s.magic_number)
        db.commit()
        return ExecutionOutcome(trade.id, status, f"ticket {pos.ticket}")

    # ---- outcomes -----------------------------------------------------------------------
    @staticmethod
    def _reject(db, signal, trade, reason, source) -> ExecutionOutcome:
        signal.status = SignalStatus.REJECTED
        signal.rejection_reason = reason[:200]
        audit(db, AuditCategory.EXECUTION, source, "execution_rejected",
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
    trade.opened_at = pos.opened_at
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
        # Filled at or beyond the stop (a gap): treat as unprotected -> emergency close.
        pos = dataclasses.replace(pos, stop_loss=None)
    protected = ensure_protection(db, trade, pos, adapter, bs.digits, now, source, magic)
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
