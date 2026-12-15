"""Global trading controls: enable/disable, emergency stop, close-all, demo/live mode.

Automated trading needs TWO keys: TRADING_ENABLED=true in .env (read by the workers at start)
AND auto-trading enabled here. Enabling is refused while an emergency stop is active, when the
.env key is off, or in live mode unless LIVE_TRADING_ALLOWED is set. Every change - refused
ones too - writes an audit event.
"""

from datetime import UTC, datetime

from sqlalchemy.orm import Session

from app.core.config import Settings
from app.domain import AccountMode, AuditCategory, Severity
from app.models import AuditEvent, StrategyControl, TradingControl
from app.strategies.registry import STRATEGIES, why_not_tradable

EXECUTION_ENGINE_READY = True   # Phase 6: execution with verified stop-loss exists


class ControlError(Exception):
    pass


def get_controls(db: Session) -> TradingControl:
    ctl = db.get(TradingControl, 1)
    if ctl is None:
        ctl = TradingControl(id=1)
        db.add(ctl)
        db.commit()
    return ctl


def _audit(db: Session, action: str, message: str, actor: str, severity=Severity.INFO, **details):
    db.add(
        AuditEvent(
            category=AuditCategory.CONTROL,
            severity=severity,
            source="controls",
            action=action,
            message=message,
            actor=actor,
            details=details,
        )
    )


def enable_auto_trading(db: Session, settings: Settings, actor: str) -> TradingControl:
    ctl = get_controls(db)
    reason = None
    if not EXECUTION_ENGINE_READY:
        reason = "execution engine not implemented yet (Phase 6)"
    elif not settings.trading_enabled:
        reason = ("TRADING_ENABLED is false in .env; set it to true and restart the workers "
                  "(second key)")
    elif ctl.emergency_stop_active:
        reason = "emergency stop is active; reset it first"
    elif ctl.mode is AccountMode.LIVE and not settings.live_trading_allowed:
        reason = "live mode is not allowed by configuration"
    if reason:
        _audit(db, "enable_refused", f"Enable auto-trading refused: {reason}", actor,
               Severity.WARNING)
        db.commit()
        raise ControlError(reason)
    ctl.auto_trading_enabled = True
    ctl.updated_by = actor
    _audit(db, "auto_trading_enabled", "Automated trading enabled", actor, mode=ctl.mode.value)
    db.commit()
    return ctl


def disable_auto_trading(db: Session, actor: str, reason: str | None = None) -> TradingControl:
    ctl = get_controls(db)
    ctl.auto_trading_enabled = False
    ctl.reason = reason
    ctl.updated_by = actor
    _audit(db, "auto_trading_disabled", "Automated trading disabled", actor, reason=reason)
    db.commit()
    return ctl


def emergency_stop(db: Session, actor: str, reason: str) -> TradingControl:
    """Block all new entries immediately. Does NOT close positions: liquidation is a separate,
    explicit action. Protection and monitoring of open positions continue."""
    ctl = get_controls(db)
    ctl.auto_trading_enabled = False
    ctl.emergency_stop_active = True
    ctl.reason = reason
    ctl.updated_by = actor
    _audit(db, "emergency_stop", f"EMERGENCY STOP: {reason}", actor, Severity.CRITICAL)
    db.commit()
    return ctl


def close_all(db: Session, actor: str, reason: str) -> TradingControl:
    """Explicit liquidation: also sets the emergency stop. Each broker worker closes every
    position carrying this system's magic number on its next cycle (and keeps trying until
    the emergency stop is reset)."""
    ctl = emergency_stop(db, actor, f"close-all: {reason}")
    ctl.close_all_requested_at = datetime.now(UTC)
    ctl.close_all_requested_by = actor
    _audit(db, "close_all_requested", f"CLOSE ALL POSITIONS requested: {reason}", actor,
           Severity.CRITICAL)
    db.commit()
    return ctl


def reset_emergency_stop(db: Session, actor: str) -> TradingControl:
    """Clears the stop (and any close-all request) but leaves auto-trading disabled; it must
    be re-enabled explicitly."""
    ctl = get_controls(db)
    ctl.emergency_stop_active = False
    ctl.close_all_requested_at = None
    ctl.close_all_requested_by = None
    ctl.updated_by = actor
    _audit(db, "emergency_stop_reset", "Emergency stop reset (auto-trading stays off)", actor,
           Severity.WARNING)
    db.commit()
    return ctl


def set_strategy_trading(db: Session, name: str, enabled: bool, actor: str,
                         reason: str | None = None) -> StrategyControl:
    """Allow or stop new trades from one strategy. A strategy that has not passed its test
    cannot be enabled."""
    if name not in STRATEGIES:
        raise ControlError(f"unknown strategy {name!r}")
    title = STRATEGIES[name].title
    if enabled and (why := why_not_tradable(name)):
        _audit(db, "strategy_enable_refused", f"Enabling {name} refused: {why}", actor,
               Severity.WARNING, strategy=name)
        db.commit()
        raise ControlError(f"{title} cannot be switched on: {why}")
    row = db.get(StrategyControl, name, populate_existing=True)
    if row is None:
        row = StrategyControl(name=name, trading_enabled=False)
        db.add(row)
    was = row.trading_enabled
    row.trading_enabled, row.updated_by = enabled, actor
    row.reason = (reason or "")[:200] or None
    _audit(db, "strategy_trading_" + ("on" if enabled else "off"),
           f"{title} ({name}): trading {'on' if enabled else 'off'}"
           + (f" - {reason}" if reason else ""), actor, Severity.WARNING, strategy=name,
           was=was, now=enabled, rules_version=STRATEGIES[name].rules_version)
    db.commit()
    return row


def set_mode(db: Session, settings: Settings, mode: AccountMode, actor: str) -> TradingControl:
    ctl = get_controls(db)
    if mode is AccountMode.LIVE and not settings.live_trading_allowed:
        _audit(db, "mode_change_refused", "Switch to live refused by configuration", actor,
               Severity.WARNING)
        db.commit()
        raise ControlError("live mode is not allowed by configuration")
    if ctl.auto_trading_enabled:
        raise ControlError("disable automated trading before changing mode")
    ctl.mode = mode
    ctl.updated_by = actor
    _audit(db, "mode_changed", f"Trading mode set to {mode.value}", actor)
    db.commit()
    return ctl
