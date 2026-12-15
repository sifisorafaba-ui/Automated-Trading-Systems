"""Strategies side by side, what each market is waiting for, and how long every step takes."""

import hashlib
import json
import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import inspect, select, text
from sqlalchemy.orm import Session

from app.analysis.engine import VERSION as TA_VERSION
from app.api.auth import operator_actor
from app.api.dashboard import _iso, _stats, _utc
from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.domain import Timeframe, TradeStatus
from app.market_data.servertime import rule_for
from app.market_data.service import TF_SECONDS, is_fresh
from app.models import (
    Broker,
    BrokerSymbol,
    Candle,
    Instrument,
    LiveStatus,
    MarketAnalysis,
    StrategyControl,
    StrategySetting,
    Trade,
    TradingAccount,
    TradingControl,
    TradingSignal,
)
from app.news import service as news
from app.risk.engine import active_limits, consecutive_losses
from app.services import controls, explain
from app.strategies.mtf_price_action import NAME as STRICT
from app.strategies.registry import STRATEGIES

router = APIRouter(tags=["strategies"])

WORKER_SILENT_S = 90
# Steps of one order, in order. "broker" steps wait for the terminal and the broker's server.
STAGES = [("duplicate_check", "Duplicate check", "broker"), ("risk", "Risk checks", "broker"),
          ("save", "Save the trade", "local"), ("broker_check", "Broker pre-check", "broker"),
          ("last_look", "Last look", "local"), ("send", "Send the order", "broker"),
          ("find_position", "Find the position", "broker"),
          ("verify_stop", "Verify the stop", "broker")]


def _spread(values: list) -> dict:
    v = sorted(values)

    def p(q):
        return round(v[min(len(v) - 1, math.ceil(q * len(v)) - 1)], 2) if v else None
    return {"n": len(v), "p50": p(.5), "p95": p(.95), "p99": p(.99)}


def slippage_r(t: Trade) -> float | None:
    """Fill against requested price, in units of the trade's risk. Positive = worse."""
    risk = abs(t.requested_price - t.initial_stop_loss)
    if t.fill_price is None or not risk:
        return None
    sign = 1 if t.direction.value == "BUY" else -1
    return float(sign * (t.fill_price - t.requested_price) / risk)


def _drawdown_r(closed: list[Trade]) -> Decimal | None:
    peak = total = worst = Decimal(0)
    for t in closed:
        total += t.r_multiple or Decimal(0)
        peak = max(peak, total)
        worst = max(worst, peak - total)
    return worst if closed else None


@router.get("/strategies")
def strategies(days: int = Query(90, ge=1, le=3650), db: Session = Depends(get_db)):
    since = datetime.now(UTC) - timedelta(days=days)
    switches = {c.name: c for c in db.scalars(select(StrategyControl))}
    settings = list(db.scalars(select(StrategySetting).order_by(StrategySetting.version)))
    out = []
    for name in [*STRATEGIES, *sorted({s.name for s in settings} - set(STRATEGIES))]:
        info, sw = STRATEGIES.get(name), switches.get(name)
        versions = [s for s in settings if s.name == name]
        ids = [s.id for s in versions]
        sigs = db.execute(select(TradingSignal.status, TradingSignal.rejection_reason).where(
            TradingSignal.strategy_setting_id.in_(ids), TradingSignal.created_at >= since)).all()
        trades = list(db.scalars(select(Trade).where(
            Trade.strategy_setting_id.in_(ids), Trade.created_at >= since)
            .order_by(Trade.closed_at, Trade.id)))
        closed = [t for t in trades if t.status is TradeStatus.CLOSED]
        slips = [x for t in trades if (x := slippage_r(t)) is not None]
        by_status: dict[str, int] = {}
        reasons: dict[str, int] = {}
        for status, reason in sigs:
            by_status[status.value] = by_status.get(status.value, 0) + 1
            if reason:
                label = explain.category(reason)
                reasons[label] = reasons.get(label, 0) + 1
        latest = versions[-1] if versions else None
        params = latest.parameters if latest else {}
        out.append({
            "name": name, "title": info.title if info else name,
            "summary": info.summary if info else "", "evidence": info.evidence if info else "",
            "tradable": bool(info and info.tradable),
            "why_not": info.why_not if info else "unknown strategy",
            "enabled": bool(info and info.tradable and sw and sw.trading_enabled),
            "switched_by": sw.updated_by if sw else None,
            "switched_at": _iso(sw.updated_at) if sw else None,
            "switch_reason": sw.reason if sw else None,
            "rules_version": info.rules_version if info else None,
            "settings_version": latest.version if latest else None,
            "settings_hash": hashlib.sha256(json.dumps(params, sort_keys=True, default=str)
                                            .encode()).hexdigest()[:8] if latest else None,
            "parameters": params,
            "trade_management": latest.trade_management if latest else {},
            "signals": {"total": len(sigs), **by_status},
            "not_traded": [{"reason": k, "count": v} for k, v in
                           sorted(reasons.items(), key=lambda x: -x[1])],
            "performance": {**_stats(closed),
                            "opened": sum(t.fill_price is not None for t in trades),
                            "max_drawdown_r": _drawdown_r(closed),
                            "avg_slippage_r": round(sum(slips) / len(slips), 3)
                            if slips else None}})
    return {"days": days, "strategies": out}


class SwitchIn(BaseModel):
    enabled: bool
    reason: str | None = None


@router.put("/strategies/{name}/trading")
def switch_strategy(name: str, body: SwitchIn, db: Session = Depends(get_db),
                    actor: str = Depends(operator_actor)):
    """Allow or stop new trades from one strategy. Never overrides the global controls, the
    emergency stop or a risk check; open positions stay protected."""
    try:
        c = controls.set_strategy_trading(db, name, body.enabled, actor, body.reason)
    except controls.ControlError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"name": c.name, "enabled": c.trading_enabled, "updated_by": c.updated_by}


def _stops_everywhere(db: Session, settings: Settings, now: datetime, lim) -> list[str]:
    """What would stop a new trade on every market right now."""
    ctl, sw = db.get(TradingControl, 1), db.get(StrategyControl, STRICT)
    out = []
    if not settings.trading_enabled:
        out.append("TRADING_ENABLED is false in .env")
    if ctl is None or ctl.emergency_stop_active:
        out.append("Emergency stop is active")
    elif not ctl.auto_trading_enabled:
        out.append("Automated trading is off")
    if sw is None or not sw.trading_enabled:
        out.append("The strategy is switched off")
    if lim is None or not lim.approved:
        out.append("Risk limits are not approved")
    elif consecutive_losses(db, now, lim.max_consecutive_losses)[0]:
        out.append("Stopped for today after consecutive losses")
    return out


@router.get("/dashboard/diagnostics")
def diagnostics(db: Session = Depends(get_db), settings: Settings = Depends(get_settings)):
    """Per market: how fresh the data is, what the strategy is waiting for and what would stop
    a trade right now."""
    now, lim = datetime.now(UTC), active_limits(db)
    live = {s.key: s.data or {} for s in db.scalars(select(LiveStatus))}
    out = []
    for bs, acc, inst, broker in db.execute(
            select(BrokerSymbol, TradingAccount, Instrument, Broker)
            .join(TradingAccount, TradingAccount.id == BrokerSymbol.account_id)
            .join(Instrument, Instrument.id == BrokerSymbol.instrument_id)
            .join(Broker, Broker.id == TradingAccount.broker_id)
            .where(TradingAccount.is_active).order_by(Instrument.id, TradingAccount.id)).all():
        data = live.get(f"symbol:{bs.id}", {})
        bar = db.scalar(select(Candle.open_time).where(
            Candle.broker_symbol_id == bs.id, Candle.timeframe == Timeframe.M5)
            .order_by(Candle.open_time.desc()).limit(1))
        analysed = db.execute(select(MarketAnalysis.as_of, MarketAnalysis.created_at).where(
            MarketAnalysis.broker_symbol_id == bs.id, MarketAnalysis.timeframe == Timeframe.M5)
            .order_by(MarketAnalysis.as_of.desc()).limit(1)).first()
        fresh = is_fresh(bar, Timeframe.M5, now, server_offset_min=acc.server_utc_offset_min or 0,
                         dst_rule=rule_for(broker))
        silent = acc.last_heartbeat_at is None or (
            now - _utc(acc.last_heartbeat_at)).total_seconds() > WORKER_SILENT_S
        tick = data.get("tick") or {}
        age = (now - datetime.fromisoformat(tick["time"])).total_seconds() if tick else None
        stops = []
        if silent or acc.connection_status.value != "connected":
            stops.append(f"The {broker.code.value} worker is not connected")
        elif not fresh:
            stops.append("No new price bars (market closed, or data delayed)")
        if not acc.trading_enabled:
            stops.append("Trading is off for this account")
        if not bs.trading_enabled:
            stops.append("Trading is off for this market")
        if lim is not None and news.context(
                db, inst.code.value, now, lim.news_blackout_before_min,
                lim.news_blackout_after_min).get("in_blackout"):
            stops.append("News blackout")
        d = data.get("decision")
        out.append({
            "instrument": inst.code.value, "broker": broker.code.value, "symbol": bs.symbol,
            "account_id": acc.id, "bid": tick.get("bid"), "ask": tick.get("ask"),
            "tick_time": tick.get("time"),
            "tick_age_s": round(age, 1) if age is not None else None,
            "last_bar": _iso(bar),
            "last_bar_closed": _iso(_utc(bar) + timedelta(seconds=TF_SECONDS[Timeframe.M5]))
            if bar else None,
            "last_analysis": _iso(analysed.created_at) if analysed else None,
            "analysis_behind": bool(bar and (analysed is None
                                             or _utc(analysed.as_of) < _utc(bar))),
            "fresh": fresh, "stops": stops,
            "decision": None if d is None else {
                **explain.decision(d["outcome"], d.get("details") or {}),
                "outcome": d["outcome"], "stage": d.get("stage"), "bar": d.get("bar"),
                "at": d.get("at"), "after_close_s": d.get("after_close_s")}})
    return {"now": now.isoformat(), "strategy": STRICT,
            "stops": _stops_everywhere(db, settings, now, lim), "markets": out}


@router.get("/dashboard/latency")
def latency(days: int = Query(90, ge=1, le=3650), db: Session = Depends(get_db)):
    """Time from a bar closing to the stop being verified, step by step."""
    now = datetime.now(UTC)
    workers = []
    for acc, broker in db.execute(select(TradingAccount, Broker).join(Broker).where(
            TradingAccount.is_active).order_by(TradingAccount.id)).all():
        row = db.get(LiveStatus, f"account:{acc.id}")
        trades = db.scalars(select(Trade).where(
            Trade.account_id == acc.id, Trade.created_at >= now - timedelta(days=days)))
        ms = [m for t in trades if (m := (t.management_state or {}).get("stage_ms"))]

        def total(where, ms=ms):
            return _spread([sum(m.get(k, 0) for k, _, w in STAGES if w == where) for m in ms])
        workers.append({
            "broker": broker.code.value, "account_id": acc.id,
            "updated_at": _iso(row.updated_at) if row else None,
            "since": (row.data or {}).get("since") if row else None,
            "market": (row.data or {}).get("metrics") if row else None,
            "orders": {"n": len(ms), "local_ms": total("local"), "broker_ms": total("broker"),
                       "stages": [{"stage": k, "label": label, "where": where,
                                   **_spread([m[k] for m in ms if k in m])}
                                  for k, label, where in STAGES]}})
    return {"now": now.isoformat(), "days": days, "workers": workers}


SHOWN = ("trading_mode", "trading_enabled", "live_trading_allowed", "market_poll_s",
         "worker_heartbeat_s", "strategy_on_bar_close", "worker_settle_s", "worker_hang_s",
         "risk_max_quote_age_s", "risk_max_snapshot_age_s", "order_max_prepare_s",
         "submitted_timeout_min", "max_correlated_risk_pct", "max_margin_usage_pct")


@router.get("/system/config")
def configuration(db: Session = Depends(get_db), s: Settings = Depends(get_settings)):
    """Which versions are in force. Safe to show: no paths, addresses or secrets."""
    lim = active_limits(db)
    schema = db.scalar(text("SELECT version_num FROM alembic_version")) \
        if inspect(db.get_bind()).has_table("alembic_version") else None
    return {"analysis_version": TA_VERSION, "database_schema": schema,
            "risk_limits": None if lim is None else {
                "version": lim.version, "approved": lim.approved, "changed_by": lim.changed_by},
            "settings": {k: getattr(s, k) for k in SHOWN}}
