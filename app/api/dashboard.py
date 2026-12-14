"""Read endpoints shaped for the dashboard: one call per panel."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.analysis.mtf import combine_htf
from app.db.session import get_db
from app.domain import (
    Bias,
    Severity,
    Timeframe,
    TradeStatus,
)
from app.market_data.servertime import rule_for
from app.market_data.service import is_fresh
from app.market_data.sessions import active_sessions
from app.models import (
    AccountSnapshot,
    AuditEvent,
    Broker,
    BrokerSymbol,
    Candle,
    Instrument,
    MarketAnalysis,
    Trade,
    TradingAccount,
    TradingControl,
)
from app.news import service as news
from app.risk.engine import active_limits, consecutive_losses, portfolio_state
from app.services.controls import EXECUTION_ENGINE_READY

router = APIRouter(tags=["dashboard"])
LIVE = (TradeStatus.PENDING, TradeStatus.SUBMITTED, TradeStatus.OPEN, TradeStatus.UNPROTECTED)


def _utc(dt):
    return None if dt is None else (dt if dt.tzinfo else dt.replace(tzinfo=UTC))


def _iso(dt):
    return _utc(dt).isoformat() if dt else None


@router.get("/dashboard/overview")
def overview(db: Session = Depends(get_db)):
    now = datetime.now(UTC)
    accounts = db.execute(select(TradingAccount, Broker).join(Broker)
                          .where(TradingAccount.is_active).order_by(TradingAccount.id)).all()
    state = portfolio_state(db, now)
    by_id = {s["account_id"]: s for s in state["accounts"]}
    acc_out = []
    for a, b in accounts:
        snap = db.scalar(select(AccountSnapshot).where(AccountSnapshot.account_id == a.id)
                         .order_by(AccountSnapshot.taken_at.desc()).limit(1))
        s = by_id.get(a.id, {})
        eq, start = s.get("equity"), s.get("day_start_equity")
        acc_out.append({
            "id": a.id, "broker": b.code.value, "broker_name": b.name, "login": a.login,
            "server": a.server, "mode": a.mode.value, "currency": a.currency,
            "connection": a.connection_status.value, "last_error": a.last_error,
            "heartbeat": _iso(a.last_heartbeat_at),
            "heartbeat_age_s": int((now - _utc(a.last_heartbeat_at)).total_seconds())
            if a.last_heartbeat_at else None,
            "trading_enabled": a.trading_enabled,
            "balance": snap.balance if snap else a.last_balance, "equity": eq,
            "margin_used": snap.margin if snap else None,
            "margin_free": snap.margin_free if snap else None,
            "floating_pl": snap.profit if snap else None,
            "daily_pl": (eq - start) if eq is not None and start is not None else None,
            "daily_loss_pct": s.get("daily_loss_pct"), "drawdown_pct": s.get("drawdown_pct"),
            "open_risk": s.get("open_risk"), "open_positions": s.get("open_positions"),
        })
    ctl = db.get(TradingControl, 1)
    lim = active_limits(db)
    locked, streak = consecutive_losses(db, now, lim.max_consecutive_losses) if lim \
        else (False, 0)
    portfolio = {k: state.get(k) for k in ("equity", "day_start_equity", "open_risk",
                                           "open_risk_pct", "daily_loss_pct", "drawdown_pct",
                                           "open_positions", "currencies")}
    if portfolio["equity"] is not None and portfolio["day_start_equity"] is not None:
        portfolio["daily_pl"] = portfolio["equity"] - portfolio["day_start_equity"]
    return {
        "now": now.isoformat(),
        "controls": {"auto_trading": ctl.auto_trading_enabled if ctl else False,
                     "emergency_stop": ctl.emergency_stop_active if ctl else False,
                     "close_all_requested": bool(ctl and ctl.close_all_requested_at),
                     "mode": ctl.mode.value if ctl else "demo",
                     "execution_ready": EXECUTION_ENGINE_READY},
        "limits": None if lim is None else {
            "approved": lim.approved, "version": lim.version,
            "risk_per_trade_pct": lim.risk_per_trade_pct,
            "max_combined_open_risk_pct": lim.max_combined_open_risk_pct,
            "max_daily_loss_pct": lim.max_daily_loss_pct,
            "max_drawdown_pct": lim.max_drawdown_pct,
            "max_consecutive_losses": lim.max_consecutive_losses},
        "lockout": {"locked": locked, "streak": streak},
        "accounts": acc_out, "portfolio": portfolio,
        "sessions": active_sessions(now),
    }


@router.get("/dashboard/market")
def market(db: Session = Depends(get_db)):
    """Per instrument and account: last price, spread, timeframe biases, news."""
    now = datetime.now(UTC)
    lim = active_limits(db)
    before, after = (lim.news_blackout_before_min, lim.news_blackout_after_min) if lim \
        else (30, 30)
    rows = db.execute(select(BrokerSymbol, TradingAccount, Instrument, Broker)
                      .join(TradingAccount, TradingAccount.id == BrokerSymbol.account_id)
                      .join(Instrument, Instrument.id == BrokerSymbol.instrument_id)
                      .join(Broker, Broker.id == TradingAccount.broker_id)
                      .where(TradingAccount.is_active)
                      .order_by(Instrument.id, TradingAccount.id)).all()
    out = {}
    for bs, acc, inst, broker in rows:
        bar = db.scalar(select(Candle).where(Candle.broker_symbol_id == bs.id,
                                             Candle.timeframe == Timeframe.M5)
                        .order_by(Candle.open_time.desc()).limit(1))
        biases = {}
        for tf in Timeframe:
            a = db.scalar(select(MarketAnalysis).where(
                MarketAnalysis.broker_symbol_id == bs.id, MarketAnalysis.timeframe == tf)
                .order_by(MarketAnalysis.as_of.desc()).limit(1))
            biases[tf.value] = a.bias.value if a else None
        htf = combine_htf(*(Bias(biases[t]) if biases[t] else Bias.NEUTRAL
                            for t in ("D1", "H4", "H1")))
        entry = out.setdefault(inst.code.value, {
            "instrument": inst.code.value, "description": inst.description,
            "news": news.context(db, inst.code.value, now, before, after), "brokers": []})
        entry["brokers"].append({
            "account_id": acc.id, "broker": broker.code.value, "symbol": bs.symbol,
            "price": bar.close if bar else None, "bar_time": _iso(bar.open_time) if bar else None,
            "spread_points": bar.spread_points if bar else None,
            "fresh": is_fresh(bar.open_time if bar else None, Timeframe.M5, now,
                              server_offset_min=acc.server_utc_offset_min or 0,
                              dst_rule=rule_for(broker)),
            "biases": biases, "htf": htf[0].value, "htf_reason": htf[1],
            "trading_enabled": bs.trading_enabled})
    return {"now": now.isoformat(), "sessions": active_sessions(now),
            "instruments": list(out.values())}


def _trade_out(t: Trade, symbol: str, broker: str, now: datetime) -> dict:
    live = (t.management_state or {}).get("live") or {}
    opened = _utc(t.opened_at)
    end = _utc(t.closed_at) or now
    return {
        "id": t.id, "account_id": t.account_id, "broker": broker, "symbol": symbol,
        "signal_id": t.signal_id, "direction": t.direction.value, "status": t.status.value,
        "volume": t.volume, "entry": t.fill_price or t.requested_price,
        "stop_loss": t.stop_loss, "initial_stop_loss": t.initial_stop_loss,
        "take_profit": t.take_profit, "current_price": live.get("price"),
        "floating_pl": live.get("profit"), "live_at": live.get("at"),
        "planned_risk": t.planned_risk_amount, "planned_risk_pct": t.planned_risk_pct,
        "opened_at": _iso(t.opened_at), "closed_at": _iso(t.closed_at),
        "duration_min": int((end - opened).total_seconds() // 60) if opened else None,
        "close_price": t.close_price, "close_reason": t.close_reason,
        "realized_pl": t.realized_pnl, "r_multiple": t.r_multiple,
        "stop_verified": t.stop_verified_at is not None,
        "break_even_done": bool((t.management_state or {}).get("break_even_done")),
    }


@router.get("/trades")
def trades(status: str = Query("open", pattern="^(open|closed|all)$"),
           limit: int = Query(100, ge=1, le=1000), db: Session = Depends(get_db)):
    now = datetime.now(UTC)
    q = (select(Trade, BrokerSymbol.symbol, Broker.code)
         .join(BrokerSymbol, BrokerSymbol.id == Trade.broker_symbol_id)
         .join(Broker, Broker.id == Trade.broker_id))
    if status == "open":
        q = q.where(Trade.status.in_(LIVE))
    elif status == "closed":
        q = q.where(Trade.status == TradeStatus.CLOSED)
    q = q.order_by(Trade.id.desc()).limit(limit)
    return [_trade_out(t, sym, code.value, now) for t, sym, code in db.execute(q).all()]


def _stats(rows) -> dict:
    pls = [t.realized_pnl or Decimal(0) for t in rows]
    rs = [t.r_multiple for t in rows if t.r_multiple is not None]
    wins = sum(1 for p in pls if p > 0)
    gross_win = sum((p for p in pls if p > 0), Decimal(0))
    gross_loss = -sum((p for p in pls if p < 0), Decimal(0))
    return {"trades": len(rows), "wins": wins, "losses": sum(1 for p in pls if p < 0),
            "win_rate": round(wins / len(rows), 4) if rows else None,
            "total_pl": sum(pls, Decimal(0)),
            "avg_r": round(sum(rs) / len(rs), 2) if rs else None,
            "total_r": sum(rs, Decimal(0)) if rs else None,
            "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else None}


@router.get("/trades/performance")
def performance(days: int = Query(3650, ge=1), db: Session = Depends(get_db)):
    since = datetime.now(UTC) - timedelta(days=days)
    rows = db.execute(select(Trade, Instrument.code, Broker.code)
                      .join(Instrument, Instrument.id == Trade.instrument_id)
                      .join(Broker, Broker.id == Trade.broker_id)
                      .where(Trade.status == TradeStatus.CLOSED, Trade.closed_at >= since)
                      .order_by(Trade.closed_at)).all()
    trades_ = [t for t, _, _ in rows]
    by_inst: dict[str, list] = {}
    by_broker: dict[str, list] = {}
    for t, inst, broker in rows:
        by_inst.setdefault(inst.value, []).append(t)
        by_broker.setdefault(broker.value, []).append(t)
    curve, total = [], Decimal(0)
    for t in trades_:
        total += t.realized_pnl or Decimal(0)
        curve.append({"at": _iso(t.closed_at), "cumulative_pl": total, "trade_id": t.id})
    return {"overall": _stats(trades_),
            "by_instrument": {k: _stats(v) for k, v in by_inst.items()},
            "by_broker": {k: _stats(v) for k, v in by_broker.items()},
            "equity_curve": curve,
            "currencies": sorted({a.currency for a in db.scalars(select(TradingAccount))})}


@router.get("/system/status")
def system_status(db: Session = Depends(get_db)):
    now = datetime.now(UTC)
    workers = []
    for a, b in db.execute(select(TradingAccount, Broker).join(Broker)
                           .where(TradingAccount.is_active).order_by(TradingAccount.id)).all():
        algo = db.scalar(select(AuditEvent.action).where(
            AuditEvent.account_id == a.id,
            AuditEvent.action.in_(("algo_trading_on", "algo_trading_off")))
            .order_by(AuditEvent.id.desc()).limit(1))
        age = (now - _utc(a.last_heartbeat_at)).total_seconds() if a.last_heartbeat_at else None
        workers.append({"broker": b.code.value, "account_id": a.id,
                        "connection": a.connection_status.value, "heartbeat": _iso(
                            a.last_heartbeat_at), "heartbeat_age_s": int(age) if age else age,
                        "healthy": a.connection_status.value == "connected" and age is not None
                        and age < 90, "last_error": a.last_error,
                        "algo_trading": None if algo is None else algo == "algo_trading_on"})
    data = []
    for bs, acc, broker in db.execute(select(BrokerSymbol, TradingAccount, Broker)
                                      .join(TradingAccount,
                                            TradingAccount.id == BrokerSymbol.account_id)
                                      .join(Broker, Broker.id == TradingAccount.broker_id)
                                      .where(TradingAccount.is_active)).all():
        last = db.scalar(select(func.max(Candle.open_time)).where(
            Candle.broker_symbol_id == bs.id, Candle.timeframe == Timeframe.M5))
        data.append({"broker": broker.code.value, "symbol": bs.symbol, "last_m5": _iso(last),
                     "fresh": is_fresh(last, Timeframe.M5, now,
                                       server_offset_min=acc.server_utc_offset_min or 0,
                                       dst_rule=rule_for(broker))})
    problems = db.scalars(select(AuditEvent).where(
        AuditEvent.occurred_at >= now - timedelta(hours=24),
        AuditEvent.severity.in_((Severity.ERROR, Severity.CRITICAL)))
        .order_by(AuditEvent.id.desc()).limit(20)).all()
    return {"now": now.isoformat(), "workers": workers, "data": data,
            "recent_problems": [_audit_out(e) for e in problems]}



def _audit_out(e: AuditEvent) -> dict:
    return {"id": e.id, "at": _iso(e.occurred_at), "category": e.category.value,
            "severity": e.severity.value, "source": e.source, "action": e.action,
            "message": e.message, "actor": e.actor, "account_id": e.account_id,
            "signal_id": e.signal_id, "trade_id": e.trade_id}


@router.get("/audit")
def audit_log(limit: int = Query(100, ge=1, le=1000), severity: Severity | None = None,
              include_debug: bool = False, db: Session = Depends(get_db)):
    q = select(AuditEvent).order_by(AuditEvent.id.desc()).limit(limit)
    if severity is not None:
        q = q.where(AuditEvent.severity == severity)
    elif not include_debug:
        q = q.where(AuditEvent.severity != Severity.DEBUG)
    return [_audit_out(e) for e in db.scalars(q)]

