"""Stop-loss protection shared by the execution engine and the trade monitor.

Rules:
* A position is protected when the broker shows a stop-loss at our level, or a TIGHTER one.
* A missing or LOOSER broker stop is put back to our level: a stop is never silently removed
  or widened.
* If protection cannot be restored after retries, the position is closed and a CRITICAL
  audit event raised (the emergency procedure). If even the close fails, the trade stays
  UNPROTECTED and every monitor cycle tries again.
"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy.orm import Session

from app.brokers.interfaces import PositionSnapshot
from app.domain import AuditCategory, Direction, Severity, TradeEventType, TradeStatus
from app.models import Trade, TradeEvent
from app.services.reporting import audit

REATTACH_ATTEMPTS = 2


def point(digits: int | None) -> Decimal:
    return Decimal(1).scaleb(-(digits if digits is not None else 5))


def stop_ok(trade: Trade, broker_sl: Decimal | None, tol: Decimal) -> bool:
    """Broker stop present and at our level or tighter (closer to price)."""
    if broker_sl is None or broker_sl <= 0:
        return False
    if trade.direction is Direction.BUY:
        return broker_sl >= trade.stop_loss - tol
    return broker_sl <= trade.stop_loss + tol


def event(db: Session, trade: Trade, kind: TradeEventType, **fields) -> TradeEvent:
    ev = TradeEvent(trade_id=trade.id, event_type=kind, **fields)
    db.add(ev)
    return ev


def ensure_protection(db: Session, trade: Trade, pos: PositionSnapshot, adapter, digits,
                      now: datetime, source: str, magic: int, must_close: bool = False) -> bool:
    """True if the position is (now) protected. Otherwise runs the emergency procedure.
    `must_close`: filled at or beyond its stop, so no stop at that level can protect it."""
    tol = point(digits) * 2
    if not must_close and stop_ok(trade, pos.stop_loss, tol):
        if pos.stop_loss != trade.stop_loss and trade.stop_verified_at is not None:
            # Broker (or a person) tightened it: accept and record, never loosen back.
            event(db, trade, TradeEventType.SL_MODIFIED, old_stop_loss=trade.stop_loss,
                  new_stop_loss=pos.stop_loss, payload={"by": "broker/external, tighter"})
            trade.stop_loss = pos.stop_loss
        if trade.stop_verified_at is None:
            event(db, trade, TradeEventType.STOP_VERIFIED, new_stop_loss=pos.stop_loss)
            trade.stop_verified_at = now
        if trade.status is TradeStatus.UNPROTECTED:
            trade.status = TradeStatus.OPEN
        return True

    audit(db, AuditCategory.EXECUTION, source, "stop_missing",
          f"Trade {trade.id} ticket {pos.ticket}: "
          + (f"filled at {pos.open_price}, beyond its stop {trade.stop_loss}; closing"
             if must_close else f"broker stop {pos.stop_loss}, expected {trade.stop_loss}; "
                                "re-attaching"), Severity.CRITICAL,
          account_id=trade.account_id, trade_id=trade.id)
    for attempt in range(1, 1 if must_close else REATTACH_ATTEMPTS + 1):
        res = adapter.modify_protection(pos.ticket, trade.stop_loss, trade.take_profit)
        event(db, trade, TradeEventType.SL_MODIFIED, old_stop_loss=pos.stop_loss,
              new_stop_loss=trade.stop_loss, broker_retcode=res.retcode,
              broker_comment=(res.comment or "")[:200],
              payload={"attempt": attempt, **res.raw})
        fresh = adapter.position(pos.ticket)
        if fresh is not None and stop_ok(trade, fresh.stop_loss, tol):
            event(db, trade, TradeEventType.STOP_VERIFIED, new_stop_loss=fresh.stop_loss)
            trade.stop_verified_at = now
            if trade.status is TradeStatus.UNPROTECTED:
                trade.status = TradeStatus.OPEN
            return True
        if fresh is None and any(d.entry == 1 for d in
                                 adapter.position_deals(pos.identifier or pos.ticket)):
            return True  # closed at the broker; the monitor will finalise it
        # Not visible and no closing deal: not proof that it is gone. Try again.

    # Emergency procedure: cannot protect -> close.
    trade.status = TradeStatus.UNPROTECTED
    event(db, trade, TradeEventType.STOP_VERIFICATION_FAILED,
          payload={"broker_stop": str(pos.stop_loss), "expected": str(trade.stop_loss)})
    res = adapter.close_position(pos.ticket, magic_number=magic,
                                 comment=f"ats:{trade.id}:emergency")
    event(db, trade, TradeEventType.EMERGENCY_CLOSE, broker_retcode=res.retcode,
          broker_comment=(res.comment or "")[:200], price=res.fill_price, payload=res.raw)
    trade.management_state = {**(trade.management_state or {}), "emergency_close": True,
                              "emergency_close_ok": res.accepted}
    audit(db, AuditCategory.EXECUTION, source, "emergency_close",
          f"Trade {trade.id} could not be protected; close "
          f"{'sent' if res.accepted else 'FAILED - manual action needed'} "
          f"(retcode {res.retcode} {res.comment})", Severity.CRITICAL,
          account_id=trade.account_id, trade_id=trade.id)
    return False
