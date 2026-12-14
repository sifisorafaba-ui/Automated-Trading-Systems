"""Risk status, decisions and the operator's risk-limit changes and approvals."""

from datetime import UTC, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.domain import AuditCategory, Severity
from app.models import RiskDecision, RiskSetting
from app.risk.engine import active_limits, consecutive_losses, portfolio_state
from app.services.reporting import audit

router = APIRouter(prefix="/risk", tags=["risk"])

LIMIT_FIELDS = ["risk_per_trade_pct", "max_daily_loss_pct", "max_drawdown_pct",
                "max_combined_open_risk_pct", "max_open_trades", "max_trades_per_instrument",
                "max_consecutive_losses", "min_risk_reward", "max_spread_points",
                "max_slippage_points", "news_blackout_before_min", "news_blackout_after_min"]


class LimitsIn(BaseModel):
    risk_per_trade_pct: Decimal | None = Field(None, gt=0, le=5)
    max_daily_loss_pct: Decimal | None = Field(None, gt=0, le=50)
    max_drawdown_pct: Decimal | None = Field(None, gt=0, le=100)
    max_combined_open_risk_pct: Decimal | None = Field(None, gt=0, le=20)
    max_open_trades: int | None = Field(None, ge=1)
    max_trades_per_instrument: int | None = Field(None, ge=1)
    max_consecutive_losses: int | None = Field(None, ge=1)
    min_risk_reward: Decimal | None = Field(None, gt=0)
    max_spread_points: int | None = Field(None, ge=0)
    max_slippage_points: int | None = Field(None, ge=0)
    news_blackout_before_min: int | None = Field(None, ge=0)
    news_blackout_after_min: int | None = Field(None, ge=0)


def _actor(x_operator: str | None = Header(default=None)) -> str:
    return x_operator or "local-operator"


def _limits_out(r: RiskSetting) -> dict:
    return {"id": r.id, "version": r.version, "approved": r.approved,
            "changed_by": r.changed_by, **{f: getattr(r, f) for f in LIMIT_FIELDS}}


@router.get("/status")
def status(db: Session = Depends(get_db), settings: Settings = Depends(get_settings)):
    now = datetime.now(UTC)
    limits = active_limits(db)
    state = portfolio_state(db, now)
    locked, streak = consecutive_losses(db, now, limits.max_consecutive_losses) \
        if limits else (False, 0)
    return {"limits": _limits_out(limits) if limits else None,
            "max_correlated_risk_pct": settings.max_correlated_risk_pct,
            "max_margin_usage_pct": settings.max_margin_usage_pct,
            "consecutive_losses": {"streak": streak, "locked_out": locked},
            "portfolio": state}


@router.get("/decisions")
def decisions(signal_id: int | None = None, account_id: int | None = None,
              limit: int = Query(50, ge=1, le=500), db: Session = Depends(get_db)):
    q = select(RiskDecision).order_by(RiskDecision.id.desc()).limit(limit)
    if signal_id is not None:
        q = q.where(RiskDecision.signal_id == signal_id)
    if account_id is not None:
        q = q.where(RiskDecision.account_id == account_id)
    return [{"id": d.id, "signal_id": d.signal_id, "account_id": d.account_id, "mode": d.mode,
             "approved": d.approved, "rejected_by": d.rejected_by, "reason": d.reason,
             "volume": d.volume, "risk_amount": d.risk_amount,
             "risk_pct_of_equity": d.risk_pct_of_equity, "margin_required": d.margin_required,
             "equity": d.equity, "checks": d.checks,
             "created_at": d.created_at.isoformat() if d.created_at else None}
            for d in db.scalars(q)]


@router.put("/limits")
def change_limits(body: LimitsIn, db: Session = Depends(get_db), actor: str = Depends(_actor)):
    """New version of the portfolio limits (unapproved). The old version stays for audit."""
    current = active_limits(db)
    if current is None:
        raise HTTPException(409, "no active limits; run python -m app.db.seed")
    changes = body.model_dump(exclude_none=True)
    if not changes:
        raise HTTPException(422, "no changes")
    values = {f: getattr(current, f) for f in LIMIT_FIELDS} | changes
    if values["risk_per_trade_pct"] > values["max_combined_open_risk_pct"]:
        raise HTTPException(422, "risk per trade cannot exceed the combined open-risk cap")
    if values["max_daily_loss_pct"] > values["max_drawdown_pct"]:
        raise HTTPException(422, "daily loss limit cannot exceed the drawdown limit")
    db.execute(update(RiskSetting).where(RiskSetting.id == current.id).values(is_active=False))
    new = RiskSetting(scope="portfolio", version=current.version + 1, is_active=True,
                      approved=False, changed_by=actor, **values)
    db.add(new)
    db.flush()
    audit(db, AuditCategory.CONTROL, "api", "risk_limits_changed",
          f"Risk limits v{new.version} (unapproved): " +
          ", ".join(f"{k}={v}" for k, v in changes.items()), Severity.WARNING, actor=actor)
    db.commit()
    return _limits_out(new)


@router.post("/limits/{setting_id}/approve")
def approve_limits(setting_id: int, db: Session = Depends(get_db),
                   actor: str = Depends(_actor)):
    row = db.get(RiskSetting, setting_id)
    if row is None or not row.is_active:
        raise HTTPException(404, "no active risk limits with that id")
    row.approved = True
    audit(db, AuditCategory.CONTROL, "api", "risk_limits_approved",
          f"Risk limits v{row.version} approved", Severity.WARNING, actor=actor)
    db.commit()
    return _limits_out(row)
