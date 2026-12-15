"""(9) Trade Monitoring Service — runs every worker cycle, whatever the controls say.

For this worker's account:
* PENDING trades were never sent (SUBMITTED is saved before sending): FAILED, risk released.
* SUBMITTED trades: adopt the position once visible. If the broker's records show the order was
  refused, or show no trace of it for `submitted_timeout_min` while connected, mark FAILED and
  release the risk. If it opened and already closed, record the close. Never sent again.
* OPEN / UNPROTECTED trades with a live position: verify the broker stop every cycle
  (protection.py), then apply trade management if enabled (break-even, ATR trailing). Stops
  only ever move in the protective direction.
* Trades whose position has gone: closed only when the broker's deals show it. Record close
  price, reason (stop-loss / take-profit / stop-out / manual / emergency), P/L incl. commission
  and swap, R multiple; release the reservation. No position and no closing deal: the risk stays
  held and the operator is alerted.
* A position that turns up for a trade already written off (our comment or order ticket, same
  symbol and direction) is adopted and protected again, with a CRITICAL alert.
* Other positions carrying our magic number are reported (CRITICAL if they have no stop), never
  silently adopted or closed.
* One trade failing a check never stops the others from being checked.
* Close-all (operator action): closes every position with our magic number.
"""

import logging
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import false, or_, select
from sqlalchemy.orm import Session

from app.brokers.interfaces import BrokerResult
from app.core.config import Settings
from app.domain import (
    AuditCategory,
    Direction,
    Severity,
    SignalStatus,
    Timeframe,
    TradeEventType,
    TradeStatus,
)
from app.execution.engine import adopt_position, broker_time_utc, comment_for
from app.execution.protection import ensure_protection, event, point
from app.models import (
    BrokerSymbol,
    MarketAnalysis,
    RiskReservation,
    StrategySetting,
    Trade,
    TradingControl,
    TradingSignal,
)
from app.risk.engine import release
from app.services.reporting import audit

log = logging.getLogger(__name__)

WATCHED = (TradeStatus.PENDING, TradeStatus.SUBMITTED, TradeStatus.OPEN,
           TradeStatus.UNPROTECTED)
OUR_COMMENT = re.compile(r"^ats:(\d+)$")
CLOSE_REASONS = {4: "stop_loss", 5: "take_profit", 6: "stop_out", 3: "system", 0: "manual",
                 1: "manual", 2: "manual"}


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


class TradeMonitor:
    def __init__(self, settings: Settings):
        self.s = settings
        self._reported_unknown: set[int] = set()
        self._check_failed: set[int] = set()
        self._absent: dict[int, datetime] = {}     # trade id -> first seen without a trace
        self._absent_alerted: set[int] = set()

    def reset(self) -> None:
        """After reconnecting: a terminal that has just come back may not show everything yet,
        so "missing since" starts again."""
        self._absent.clear()

    def run(self, db: Session, account_id: int, adapter, now: datetime,
            source: str = "monitor") -> dict:
        snaps = adapter.positions(self.s.magic_number)
        positions = {p.ticket: p for p in snaps}
        by_id = {**{p.identifier: p for p in snaps if p.identifier}, **positions}
        ids = list(db.scalars(select(Trade.id).where(
            Trade.account_id == account_id, Trade.status.in_(WATCHED)).order_by(Trade.id)))
        report = {"positions": len(positions), "trades": len(ids), "adopted": 0, "closed": 0,
                  "failed": 0, "protected": 0, "unprotected": 0, "unknown": 0, "missing": 0,
                  "errors": 0}
        known: set[int] = set()
        for trade_id in ids:
            def check(trade_id=trade_id):
                self._check(db, db.get(Trade, trade_id), by_id, adapter, now, source, report,
                            known)
            self._guarded(db, trade_id, account_id, source, report, check)

        for ticket, pos in positions.items():
            if ticket in known or pos.identifier in known:
                continue
            t = self._written_off(db, account_id, pos)
            if t is not None:
                def adopt(t=t, pos=pos):
                    self._adopt_late(db, t, pos, adapter, now, source)
                    report["adopted"] += 1
                self._guarded(db, t.id, account_id, source, report, adopt)
            elif ticket not in self._reported_unknown:
                self._reported_unknown.add(ticket)
                report["unknown"] += 1
                audit(db, AuditCategory.EXECUTION, source, "unknown_position",
                      f"Position {ticket} {pos.direction.value} {pos.volume} {pos.symbol} has our "
                      f"magic number but no trade record; stop {pos.stop_loss}. Not touched.",
                      Severity.CRITICAL if pos.stop_loss is None else Severity.WARNING,
                      account_id=account_id)

        ctl = db.get(TradingControl, 1, populate_existing=True)
        if ctl is not None and ctl.close_all_requested_at is not None:
            trades = db.scalars(select(Trade).where(Trade.id.in_(ids))).all()
            self._close_all(db, ctl, positions, trades, adapter, source, account_id)
        db.flush()
        return report

    def _guarded(self, db, trade_id, account_id, source, report, fn) -> None:
        """Run one trade's check and save it. A failure is rolled back, reported once until the
        check works again, and the remaining trades are still checked."""
        try:
            fn()
            db.commit()
            self._check_failed.discard(trade_id)
        except Exception as exc:
            db.rollback()
            report["errors"] += 1
            log.exception("check of trade %s failed", trade_id)
            if trade_id not in self._check_failed:
                self._check_failed.add(trade_id)
                audit(db, AuditCategory.EXECUTION, source, "trade_check_failed",
                      f"Trade {trade_id} could not be checked: {type(exc).__name__}: {exc}",
                      Severity.CRITICAL, account_id=account_id, trade_id=trade_id)
                db.commit()

    def _check(self, db, t, by_id, adapter, now, source, report, known) -> None:
        bs = db.get(BrokerSymbol, t.broker_symbol_id)
        if t.broker_position_ticket:
            known.add(t.broker_position_ticket)
        if t.status in (TradeStatus.PENDING, TradeStatus.SUBMITTED):
            self._unresolved(db, t, bs, adapter, now, source, report, known)
            return
        pos = by_id.get(t.broker_position_ticket) or by_id.get(self._position_id(t))
        if pos is None:
            self._gone(db, t, adapter, now, source, report)
            return
        self._absent.pop(t.id, None)
        self._absent_alerted.discard(t.id)
        known.add(pos.ticket)
        if pos.ticket != t.broker_position_ticket:     # the broker reopened it, e.g. for swap
            t.broker_position_ticket = pos.ticket
        # Live values for the dashboard (it never talks to MT5 itself).
        t.management_state = {**(t.management_state or {}), "live": {
            "price": str(pos.price_current) if pos.price_current is not None else None,
            "profit": str(pos.profit), "broker_stop": str(pos.stop_loss),
            "at": now.isoformat()}}
        if ensure_protection(db, t, pos, adapter, bs.digits, now, source, self.s.magic_number):
            report["protected"] += 1
            if t.status is TradeStatus.OPEN:
                self._manage(db, t, pos, bs, adapter, now, source)
        else:
            report["unprotected"] += 1

    # ---- states -------------------------------------------------------------------------
    @staticmethod
    def _position_id(t: Trade) -> int | None:
        """The id the broker files this position's deals under."""
        return (t.management_state or {}).get("position_id") or t.broker_position_ticket

    def _missing_for(self, t: Trade, now: datetime) -> timedelta:
        return now - self._absent.setdefault(t.id, now)

    def _unresolved(self, db, t, bs, adapter, now, source, report, known):
        pos = adapter.find_position(bs.symbol, t.broker_order_ticket, comment_for(t.id))
        if pos is not None:
            self._absent.pop(t.id, None)
            adopt_position(db, t, pos, adapter, bs, now, source, self.s.magic_number)
            known.add(pos.ticket)
            report["adopted"] += 1
            return
        if t.status is TradeStatus.PENDING:
            # Another process could be preparing it this second; after a minute nobody is.
            if now - _utc(t.created_at) > timedelta(minutes=1):
                self._fail(db, t, now, source, report, "the order was never sent")
            return
        trace = adapter.order_trace(t.broker_order_ticket, comment_for(t.id),
                                    self.s.magic_number, _utc(t.created_at))
        if trace.state == "refused":
            self._fail(db, t, now, source, report, f"refused by the broker ({trace.detail})")
            return
        if trace.state == "filled":
            deals = adapter.position_deals(trace.position_id)
            if any(d.entry == 1 for d in deals):       # opened and closed between two checks
                t.broker_position_ticket = trace.position_id
                self._finalise(db, t, deals, now, source)
                report["closed"] += 1
                return
        waited = self._missing_for(t, now)
        limit = timedelta(minutes=self.s.submitted_timeout_min)
        if waited < limit:
            return
        if trace.state == "absent":
            self._fail(db, t, now, source, report,
                       f"no trace of the order at the broker for {waited.total_seconds() / 60:.0f}"
                       " min")
            return
        report["missing"] += 1                         # it exists: the risk stays held
        self._alert_once(db, t, source, "order_unresolved",
                         f"Trade {t.id}: the broker shows the order as {trace.state} "
                         f"({trace.detail}) but no position yet; its risk stays held")

    def _fail(self, db, t, now, source, report, reason):
        self._absent.pop(t.id, None)
        t.status = TradeStatus.FAILED
        event(db, t, TradeEventType.RECONCILED, payload={"result": reason})
        self._release(db, t, reason, now)
        signal = db.get(TradingSignal, t.signal_id) if t.signal_id else None
        if signal is not None and signal.status in (SignalStatus.CONFIRMED,
                                                    SignalStatus.EXPIRED):
            signal.status, signal.rejection_reason = SignalStatus.REJECTED, reason[:200]
        report["failed"] += 1
        audit(db, AuditCategory.EXECUTION, source, "order_failed",
              f"Trade {t.id}: {reason}; marked FAILED and risk released", Severity.WARNING,
              account_id=t.account_id, trade_id=t.id)

    def _alert_once(self, db, t, source, action, message):
        if t.id not in self._absent_alerted:
            self._absent_alerted.add(t.id)
            audit(db, AuditCategory.EXECUTION, source, action, message, Severity.CRITICAL,
                  account_id=t.account_id, trade_id=t.id)

    def _gone(self, db, t, adapter, now, source, report):
        """The position is not in the broker's list. It is closed when the deals say so."""
        deals = adapter.position_deals(self._position_id(t))
        closed = sum((d.volume for d in deals if d.entry == 1), Decimal(0))
        waited = self._missing_for(t, now)
        give_up = waited >= timedelta(minutes=self.s.position_missing_close_min)
        if closed >= t.volume or give_up:
            if closed < t.volume:
                audit(db, AuditCategory.EXECUTION, source, "position_lost",
                      f"Trade {t.id}: neither the position nor its closing deal was seen for "
                      f"{waited.total_seconds() / 60:.0f} min; recorded as closed, reason "
                      f"unknown. Check ticket {t.broker_position_ticket} in MT5",
                      Severity.CRITICAL, account_id=t.account_id, trade_id=t.id)
            self._absent.pop(t.id, None)
            self._finalise(db, t, deals, now, source, unknown=closed < t.volume)
            report["closed"] += 1
            return
        report["missing"] += 1
        if waited >= timedelta(minutes=self.s.position_missing_alert_min):
            self._alert_once(db, t, source, "position_missing",
                             f"Trade {t.id}: ticket {t.broker_position_ticket} is not in the "
                             f"broker's list and no closing deal is shown; risk stays held")

    def _written_off(self, db, account_id, pos) -> Trade | None:
        """The trade a position belongs to, if we had given up on that trade."""
        m = OUR_COMMENT.match(pos.comment or "")
        refs = [x for x in (pos.ticket, pos.identifier) if x]
        found = list(db.scalars(select(Trade).where(
            Trade.account_id == account_id, or_(
                Trade.id == int(m[1]) if m else false(),
                Trade.broker_order_ticket.in_(refs), Trade.broker_position_ticket.in_(refs)))))
        for t in found:
            bs = db.get(BrokerSymbol, t.broker_symbol_id)
            gave_up = t.status in (TradeStatus.FAILED, TradeStatus.REJECTED) or (
                t.status is TradeStatus.CLOSED and t.close_reason == "unknown")
            if gave_up and bs.symbol == pos.symbol and t.direction is pos.direction:
                return t
        return None

    def _adopt_late(self, db, t, pos, adapter, now, source):
        was = t.status.value
        clash = t.opportunity_key and db.scalar(select(Trade.id).where(
            Trade.account_id == t.account_id, Trade.opportunity_key == t.opportunity_key,
            Trade.id != t.id, Trade.status != TradeStatus.REJECTED))
        if clash:
            t.opportunity_key = None             # keep both: being protected matters more
        t.closed_at = t.close_price = t.close_reason = t.realized_pnl = t.r_multiple = None
        bs = db.get(BrokerSymbol, t.broker_symbol_id)
        status = adopt_position(db, t, pos, adapter, bs, now, source, self.s.magic_number)
        audit(db, AuditCategory.EXECUTION, source, "late_position_adopted",
              f"Trade {t.id} was {was} but ticket {pos.ticket} {pos.symbol} is open at the "
              f"broker; now watched again ({status})", Severity.CRITICAL,
              account_id=t.account_id, trade_id=t.id)

    def _finalise(self, db, t, deals, now, source, unknown=False):
        outs, ins = ([d for d in deals if d.entry == e] for e in (1, 0))
        if t.fill_price is None and ins:             # closed before we ever saw the position
            t.fill_price = ins[0].price
            t.opened_at = broker_time_utc(db, t.account_id, ins[0].time)
            signal = db.get(TradingSignal, t.signal_id) if t.signal_id else None
            if signal is not None:
                signal.status = SignalStatus.EXECUTED
        realized = sum((d.profit + d.commission + d.swap for d in deals), Decimal(0))
        t.commission = sum((d.commission for d in deals), Decimal(0))
        t.swap = sum((d.swap for d in deals), Decimal(0))
        t.realized_pnl = realized
        if outs:
            last = max(outs, key=lambda d: d.time)
            t.close_price = last.price
            t.closed_at = broker_time_utc(db, t.account_id, last.time)
            reason = CLOSE_REASONS.get(last.reason, f"reason_{last.reason}")
        else:
            t.closed_at, reason = now, "unknown"
        if (t.management_state or {}).get("emergency_close"):
            reason = "emergency"
        if (t.management_state or {}).get("close_all"):
            reason = "close_all"
        if unknown:
            reason = "unknown"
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
            try:
                res = adapter.close_position(ticket, magic_number=self.s.magic_number,
                                             comment="ats:close_all")
            except Exception as exc:         # keep going: the other positions still need closing
                log.exception("close-all failed for ticket %s", ticket)
                res = BrokerResult(False, -1, f"{type(exc).__name__}: {exc}")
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
