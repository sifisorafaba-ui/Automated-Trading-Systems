"""Phase 1 API: health and trading controls.

No authentication yet: run bound to 127.0.0.1 only. Role-protected controls arrive with the
dashboard (Phase 8) and are a precondition for any VPS deployment.
"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.auth import operator_actor
from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.domain import AccountMode
from app.services import controls

router = APIRouter()
public = APIRouter()   # no login: /health only


class ControlsOut(BaseModel):
    auto_trading_enabled: bool
    emergency_stop_active: bool
    mode: AccountMode
    reason: str | None
    updated_by: str | None
    execution_engine_ready: bool
    close_all_requested: bool = False


class ReasonIn(BaseModel):
    reason: str


class ModeIn(BaseModel):
    mode: AccountMode


def _out(ctl) -> ControlsOut:
    return ControlsOut(
        auto_trading_enabled=ctl.auto_trading_enabled,
        emergency_stop_active=ctl.emergency_stop_active,
        mode=ctl.mode,
        reason=ctl.reason,
        updated_by=ctl.updated_by,
        execution_engine_ready=controls.EXECUTION_ENGINE_READY,
        close_all_requested=ctl.close_all_requested_at is not None,
    )


@public.get("/health")
def health(settings: Settings = Depends(get_settings), db: Session = Depends(get_db)) -> dict:
    try:
        db.execute(text("SELECT 1"))
        database = "ok"
    except Exception as exc:  # report, don't crash the health probe
        database = f"error: {type(exc).__name__}"
    trading_enabled = False
    if database == "ok":
        ctl = controls.get_controls(db)
        trading_enabled = (settings.trading_enabled and ctl.auto_trading_enabled
                           and not ctl.emergency_stop_active)
    return {
        "status": "healthy" if database == "ok" else "degraded",
        "app": settings.app_name,
        "environment": settings.environment,
        "database": database,
        "trading_enabled": trading_enabled,
        "env_trading_enabled": settings.trading_enabled,
        "trading_mode": settings.trading_mode.value,
    }


@router.get("/controls", response_model=ControlsOut)
def get_controls(db: Session = Depends(get_db)):
    return _out(controls.get_controls(db))


@router.post("/controls/enable", response_model=ControlsOut)
def enable(db: Session = Depends(get_db), settings: Settings = Depends(get_settings),
           actor: str = Depends(operator_actor)):
    try:
        return _out(controls.enable_auto_trading(db, settings, actor))
    except controls.ControlError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/controls/disable", response_model=ControlsOut)
def disable(db: Session = Depends(get_db), actor: str = Depends(operator_actor)):
    return _out(controls.disable_auto_trading(db, actor))


@router.post("/controls/emergency-stop", response_model=ControlsOut)
def emergency_stop(body: ReasonIn, db: Session = Depends(get_db),
                   actor: str = Depends(operator_actor)):
    return _out(controls.emergency_stop(db, actor, body.reason))


@router.post("/controls/close-all", response_model=ControlsOut)
def close_all(body: ReasonIn, db: Session = Depends(get_db), actor: str = Depends(operator_actor)):
    """Emergency stop + close every position of this system at both brokers."""
    return _out(controls.close_all(db, actor, body.reason))


@router.post("/controls/emergency-stop/reset", response_model=ControlsOut)
def reset_emergency_stop(db: Session = Depends(get_db), actor: str = Depends(operator_actor)):
    return _out(controls.reset_emergency_stop(db, actor))


@router.post("/controls/mode", response_model=ControlsOut)
def set_mode(body: ModeIn, db: Session = Depends(get_db),
             settings: Settings = Depends(get_settings), actor: str = Depends(operator_actor)):
    try:
        return _out(controls.set_mode(db, settings, body.mode, actor))
    except controls.ControlError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
