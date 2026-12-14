"""(10) Database and Reporting Service — audit logging helper and performance queries.

(11) Dashboard and UI = app/api (FastAPI, now) + dashboard/ (React, Phase 8).
"""

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.domain import AuditCategory, Severity, TradeStatus
from app.models import AuditEvent, Trade


def audit(db: Session, category: AuditCategory, source: str, action: str, message: str,
          severity: Severity = Severity.INFO, **refs_and_details) -> AuditEvent:
    refs = {k: refs_and_details.pop(k, None) for k in ("account_id", "signal_id", "trade_id",
                                                        "actor")}
    event = AuditEvent(category=category, source=source, action=action, message=message,
                       severity=severity, details=refs_and_details, **refs)
    db.add(event)
    return event


@dataclass(frozen=True)
class PerformanceSummary:
    total_trades: int
    wins: int
    losses: int
    win_rate: Decimal | None
    total_pnl: Decimal
    avg_r_multiple: Decimal | None


def performance(db: Session, account_id: int | None = None,
                instrument_id: int | None = None) -> PerformanceSummary:
    q = select(Trade).where(Trade.status == TradeStatus.CLOSED)
    if account_id is not None:
        q = q.where(Trade.account_id == account_id)
    if instrument_id is not None:
        q = q.where(Trade.instrument_id == instrument_id)
    sub = q.subquery()
    row = db.execute(
        select(
            func.count(),
            func.count().filter(sub.c.realized_pnl > 0),
            func.count().filter(sub.c.realized_pnl < 0),
            func.coalesce(func.sum(sub.c.realized_pnl), 0),
            func.avg(sub.c.r_multiple),
        ).select_from(sub)
    ).one()
    total, wins, losses, pnl, avg_r = row
    return PerformanceSummary(
        total_trades=total,
        wins=wins,
        losses=losses,
        win_rate=(Decimal(wins) / Decimal(total)).quantize(Decimal("0.0001")) if total else None,
        total_pnl=Decimal(str(pnl)),
        avg_r_multiple=Decimal(str(avg_r)).quantize(Decimal("0.01")) if avg_r is not None else None,
    )
