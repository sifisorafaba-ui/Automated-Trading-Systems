"""Strategy decisions and trading signals."""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.market import _symbol
from app.db.session import get_db
from app.domain import CanonicalInstrument, SignalStatus
from app.models import BrokerSymbol, TradingSignal
from app.services import explain
from app.strategies import service as signals
from app.strategies.interfaces import NoTrade

router = APIRouter(tags=["signals"])


def _signal_out(s: TradingSignal, symbol: str, full: bool = False) -> dict:
    out = {
        "strategy": s.strategy.name, "strategy_version": s.strategy.version,
        "opportunity": s.opportunity_key,
        "why": explain.rejection(s.rejection_reason) if s.rejection_reason else None,
        "id": s.id, "uid": s.signal_uid, "account_id": s.account_id, "symbol": symbol,
        "status": s.status.value, "direction": s.direction.value, "setup_type": s.setup_type,
        "trigger_bar_time": s.trigger_bar_time.isoformat(),
        "htf_bias": {"d1": s.d1_bias.value, "h4": s.h4_bias.value, "h1": s.h1_bias.value},
        "entry": s.entry_price, "stop_loss": s.stop_loss, "take_profit": s.take_profit,
        "risk_reward": s.risk_reward, "score": s.score, "rejection_reason": s.rejection_reason,
        "created_at": s.created_at.isoformat() if s.created_at else None,
    }
    if full:
        out["decision_inputs"] = s.decision_inputs
        out["analysis_ids"] = sorted(a.id for a in s.analyses)
    return out


@router.get("/strategy/{account_id}/{instrument}/evaluate")
def evaluate_now(account_id: int, instrument: CanonicalInstrument,
                 db: Session = Depends(get_db)):
    """Run the strategy on the stored data right now and explain the decision. Stores
    nothing."""
    bs, acc = _symbol(db, account_id, instrument)
    ev = signals.evaluate(db, bs, acc, datetime.now(UTC))
    d = ev.decision
    if isinstance(d, NoTrade):
        return {"symbol": bs.symbol, "outcome": "no_trade", "reason": d.reason,
                "stage": d.stage, "details": d.details}
    return {"symbol": bs.symbol, "outcome": signals.describe(d),
            "direction": d.direction.value, "setup_type": d.setup_type,
            "entry": d.entry_price, "stop_loss": d.stop_loss, "take_profit": d.take_profit,
            "risk_reward": d.risk_reward, "score": d.score,
            "rejection_reason": d.rejection_reason, "details": d.decision_inputs}


@router.get("/signals")
def list_signals(account_id: int | None = None, status: SignalStatus | None = None,
                 limit: int = Query(50, ge=1, le=500), db: Session = Depends(get_db)):
    q = select(TradingSignal, BrokerSymbol.symbol).join(
        BrokerSymbol, BrokerSymbol.id == TradingSignal.broker_symbol_id)
    if account_id is not None:
        q = q.where(TradingSignal.account_id == account_id)
    if status is not None:
        q = q.where(TradingSignal.status == status)
    rows = db.execute(q.order_by(TradingSignal.trigger_bar_time.desc(),
                                 TradingSignal.id.desc()).limit(limit)).all()
    return [_signal_out(s, sym) for s, sym in rows]


@router.get("/signals/{signal_id}")
def get_signal(signal_id: int, db: Session = Depends(get_db)):
    row = db.execute(select(TradingSignal, BrokerSymbol.symbol).join(
        BrokerSymbol, BrokerSymbol.id == TradingSignal.broker_symbol_id)
        .where(TradingSignal.id == signal_id)).first()
    if row is None:
        raise HTTPException(404, "signal not found")
    return _signal_out(row[0], row[1], full=True)
