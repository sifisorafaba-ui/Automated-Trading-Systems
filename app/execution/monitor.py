"""(9) Trade Monitoring Service — runs every worker cycle, whatever the controls say.

For this worker's account:
* SUBMITTED trades: adopt the position once visible; after `submitted_timeout_min` with no
  position, mark FAILED and release the risk (or finalise, if it already opened and closed).
* OPEN / UNPROTECTED trades with a live position: verify the broker stop every cycle
  (protection.py), then apply trade management if enabled (break-even, ATR trailing). Stops
  only ever move in the protective direction.
* Trades whose position has gone: read the broker's deals, record close price, reason
  (stop-loss / take-profit / stop-out / manual / emergency), P/L incl. commission and swap,
  R multiple; release the reservation.
* Positions carrying our magic number but unknown to the database are reported (CRITICAL if
  they have no stop), never silently adopted or closed.
* Close-all (operator action): closes every position with our magic number.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.domain import (
    AuditCategory,
    Direction,
    Severity,
    Timeframe,
    TradeEventType,
    TradeStatus,
)
from app.execution.engine import adopt_position, comment_for
from app.execution.protection import ensure_protection, event, point
from app.models import (
    BrokerSymbol,
    MarketAnalysis,
    RiskReservation,
    StrategySetting,
    Trade,
    TradingControl,
)
from app.risk.engine import release
from app.services.reporting import audit

LIVE = (TradeStatus.SUBMITTED, TradeStatus.OPEN, TradeStatus.UNPROTECTED)
CLOSE_REASONS = {4: "stop_loss", 5: "take_profit", 6: "stop_out", 3: "system", 0: "manual",
                 1: "manual", 2: "manual"}


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


class TradeMonitor:
    def __init__(self, settings: Settings):
        self.s = settings
        self._reported_unknown: set[int] = set()

    def run(self, db: Session, account_id: int, adapter, now: datetime,
            source: str = "monitor") -> dict:
        positions = {p.ticket: p for p in adapter.positions(self.s.magic_number)}
        trades = db.scalars(select(Trade).where(Trade.account_id == account_id,
                                                Trade.status.in_(LIVE))).all()
        report = {"positions": len(positions), "trades": len(trades), "adopted": 0,
                  "closed": 0, "failed": 0, "protected": 0, "unprotected": 0, "unknown": 0}
        known = set()
        for t in trades:
            bs = db.get(BrokerSymbol, t.broker_symbol_id)
            if t.broker_position_ticket:
                known.add(t.broker_position_ticket)
            if t.status is TradeStatus.SUBMITTED:
                self._submitted(db, t, bs, adapter, now, source, report, known)
                continue
            pos = positions.get(t.broker_position_ticket)
            if pos is None:
                self._finalise(db, t, adapter, now, source)
                report["closed"] += 1
                continue
            # Live values for the dashboard (it never talks to MT5 itself).
            t.management_state = {**(t.management_state or {}), "live": {
                "price": str(pos.price_current) if pos.price_current is not None else None,
                "profit": str(pos.profit), "broker_stop": str(pos.stop_loss),
                "at": now.isoformat()}}
            if ensure_protection(db, t, pos, adapter, bs.digits, now, source,
                                 self.s.magic_number):
                report["protected"] += 1
                if t.status is TradeStatus.OPEN:
                    self._manage(db, t, pos, bs, adapter, now, source)
            else:
                report["unprotected"] += 1

        for ticket, pos in positions.items():
            if ticket not in known and ticket not in self._reported_unknown:
                self._reported_unknown.add(ticket)
                report["unknown"] += 1
                audit(db, AuditCategory.EXECUTION, source, "unknown_position",
                      f"Position {ticket} {pos.direction.value} {pos.volume} {pos.symbol} has our "
                      f"magic number but no trade record; stop {pos.stop_loss}. Not touched.",
                      Severity.CRITICAL if pos.stop_loss is None else Severity.WARNING,
                      account_id=account_id)

        ctl = db.get(TradingControl, 1)
        if ctl is not None and ctl.close_all_requested_at is not None:
            self._close_all(db, ctl, positions, trades, adapter, source, account_id)
        db.flush()
        return report

    # ---- states -------------------------------------------------------------------------
    def _submitted(self, db, t, bs, adapter, now, source, report, known):
        pos = adapter.find_position(bs.symbol, t.broker_order_ticket, comment_for(t.id))
        if pos is not None:
            adopt_position(db, t, pos, adapter, bs, now, source, self.s.magic_number)
            known.add(pos.ticket)
            report["adopted"] += 1
            return
        age = now - _utc(t.created_at) if t.created_at else timedelta(0)
        if age < timedelta(minutes=self.s.submitted_timeout_min):
            return
        deals = adapter.position_deals(t.broker_order_ticket) if t.broker_order_ticket else []
        if deals:   # it opened and already closed between cycles
            t.broker_position_ticket = t.broker_order_ticket
            self._finalise(db, t, adapter, now, source, deals)
            report["closed"] += 1
            return
        t.status = TradeStatus.FAILED
        event(db, t, TradeEventType.RECONCILED, payload={"result": "no position, no deals"})
        self._release(db, t, "order never produced a position", now)
        report["failed"] += 1
        audit(db, AuditCategory.EXECUTION, source, "order_failed",
              f"Trade {t.id}: no position after {age.total_seconds() / 60:.0f} min; "
              f"marked FAILED and risk released", Severity.WARNING,
              account_id=t.account_id, trade_id=t.id)

    def _finalise(self, db, t, adapter, now, source, deals=None):
        deals = deals if deals is not None else adapter.position_deals(t.broker_position_ticket)
        outs = [d for d in deals if d.entry == 1]
        realized = sum((d.profit + d.commission + d.swap for d in deals), Decimal(0))
        t.commission = sum((d.commission for d in deals), Decimal(0))
        t.swap = sum((d.swap for d in deals), Decimal(0))
        t.realized_pnl = realized
        if outs:
            last = max(outs, key=lambda d: d.time)
            t.close_price, t.closed_at = last.price, last.time
            reason = CLOSE_REASONS.get(last.reason, f"reason_{last.reason}")
        else:
            t.closed_at, reason = now, "unknown"
        if (t.management_state or {}).get("emergency_close"):
            reason = "emergency"
        if (t.management_state or {}).get("close_all"):
            reason = "close_all"
        t.close_reason = reason
        t.r_multiple = (realized / t.planned_risk_amount).quantize(Decimal("0.01")) \
            if t.planned_risk_amount else None
        t.status = TradeStatus.CLOSED
        event(db, t, TradeEventType.CLOSED, price=t.close_price,
              payload={"reason": reason, "realized_pnl": str(realized),
                       "deals": [d.ticket for d in deals]})
        self._release(db, t, f"position closed ({reason})", now)
        audit(db, AuditCategory.EXECUTION, source, "trade_closed",
              f"Trade {t.id} closed by {reason}: P/L {realized} ({t.r_multiple}R)",
              account_id=t.account_id, trade_id=t.id)

    @staticmethod
    def _release(db, t, reason, now):
        rid = (t.management_state or {}).get("reservation_id")
        if rid is None:
            rid = db.scalar(select(RiskReservation.id).where(RiskReservation.trade_id == t.id))
        if rid is not None:
            release(db, rid, reason, now)

    # ---- trade management (break-even, trailing) ----------------------------------------
    def _manage(self, db, t, pos, bs, adapter, now, source):
        strat = db.get(StrategySetting, t.strategy_setting_id) if t.strategy_setting_id else None
        cfg = (strat.trade_management if strat else None) or {}
        price = pos.price_current
        if price is None:
            return
        buy = t.direction is Direction.BUY
        risk = abs(t.fill_price - t.initial_stop_loss) if t.fill_price else None
        if not risk:
            return
        pt = point(bs.digits)
        min_gap = (bs.stops_level_points or 0) * pt
        state = dict(t.management_state or {})
        candidates: list[tuple[Decimal, TradeEventType, str]] = []

        be = cfg.get("break_even") or {}
        if be.get("enabled") and not state.get("break_even_done"):
            moved = (price - t.fill_price) if buy else (t.fill_price - price)
            if moved >= Decimal(str(be.get("trigger_r", 1.0))) * risk:
                off = Decimal(str(be.get("offset_points", 0))) * pt
                candidates.append((t.fill_price + off if buy else t.fill_price - off,
                                   TradeEventType.BREAK_EVEN, "break_even_done"))

        tr = cfg.get("trailing_stop") or {}
        if tr.get("enabled") and tr.get("mode", "atr") == "atr":
            atr = db.scalar(select(MarketAnalysis.atr14).where(
                MarketAnalysis.broker_symbol_id == bs.id,
                MarketAnalysis.timeframe == Timeframe.M15)
                .order_by(MarketAnalysis.as_of.desc()).limit(1))
            if atr:
                dist = Decimal(str(tr.get("atr_mult", 1.5))) * atr
                candidates.append((price - dist if buy else price + dist,
                                   TradeEventType.TRAILING_UPDATE, ""))

        for new_sl, kind, flag in candidates:
            new_sl = new_sl.quantize(pt)
            tighter = new_sl > t.stop_loss if buy else new_sl < t.stop_loss
            valid = (price - new_sl >= min_gap) if buy else (new_sl - price >= min_gap)
            if not (tighter and valid):
                continue
            res = adapter.modify_protection(pos.ticket, new_sl, t.take_profit)
            event(db, t, kind, old_stop_loss=t.stop_loss, new_stop_loss=new_sl,
                  broker_retcode=res.retcode, broker_comment=(res.comment or "")[:200],
                  payload=res.raw)
            if res.accepted:
                t.stop_loss = new_sl
                if flag:
                    state[flag] = True
        t.management_state = state

    # ---- operator close-all -------------------------------------------------------------
    def _close_all(self, db, ctl, positions, trades, adapter, source, account_id):
        by_ticket = {t.broker_position_ticket: t for t in trades if t.broker_position_ticket}
        for ticket, pos in positions.items():
            res = adapter.close_position(ticket, magic_number=self.s.magic_number,
                                         comment="ats:close_all")
            t = by_ticket.get(ticket)
            if t is not None:
                t.management_state = {**(t.management_state or {}), "close_all": True}
                event(db, t, TradeEventType.EMERGENCY_CLOSE, broker_retcode=res.retcode,
                      broker_comment=(res.comment or "")[:200], payload=res.raw)
            audit(db, AuditCategory.CONTROL, source, "close_all_position",
                  f"Close-all: ticket {ticket} {pos.symbol} "
                  f"{'closed' if res.accepted else 'FAILED'} ({res.retcode} {res.comment})",
                  Severity.CRITICAL if not res.accepted else Severity.WARNING,
                  account_id=account_id, actor=ctl.close_all_requested_by)
