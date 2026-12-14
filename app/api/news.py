"""Economic calendar, blackouts and imports."""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.auth import operator_actor
from app.core.config import Settings, get_settings
from app.db.session import get_db
from app.domain import AuditCategory, CanonicalInstrument, NewsImpact
from app.models import AuditEvent
from app.news import service as news
from app.news.interfaces import CalendarEvent
from app.risk.engine import active_limits
from app.services.reporting import audit

router = APIRouter(prefix="/news", tags=["news"])


def _local(dt: datetime) -> str:
    """Display time in this computer's local time zone (stored and compared in UTC)."""
    return dt.astimezone().isoformat()


def _out(e) -> dict:
    t = e.scheduled_at if e.scheduled_at.tzinfo else e.scheduled_at.replace(tzinfo=UTC)
    return {"id": e.id, "title": e.title, "currency": e.currency, "impact": e.impact.value,
            "category": e.category, "at_utc": t.isoformat(), "at_local": _local(t),
            "forecast": e.forecast, "previous": e.previous, "actual": e.actual,
            "affected_instruments": e.affected_instruments, "provider": e.provider}


@router.get("/upcoming")
def upcoming(hours: int = Query(48, ge=1, le=336), impact: NewsImpact = NewsImpact.MEDIUM,
             instrument: CanonicalInstrument | None = None, db: Session = Depends(get_db)):
    rows = news.upcoming(db, datetime.now(UTC), hours, impact,
                         instrument.value if instrument else None)
    return [_out(e) for e in rows]


@router.get("/status")
def status(db: Session = Depends(get_db), settings: Settings = Depends(get_settings)):
    """Blackout state per instrument right now, next high-impact event, calendar freshness."""
    now = datetime.now(UTC)
    lim = active_limits(db)
    before, after = (lim.news_blackout_before_min, lim.news_blackout_after_min) if lim else (30, 30)
    last = db.scalar(select(func.max(AuditEvent.occurred_at)).where(
        AuditEvent.action.in_(("calendar_refreshed", "calendar_imported"))))
    return {"provider": settings.news_provider, "last_refresh": last.isoformat() if last else None,
            "window_min": {"before": before, "after": after},
            "instruments": {c.value: news.context(db, c.value, now, before, after)
                            for c in CanonicalInstrument}}


class EventIn(BaseModel):
    event_id: str | None = None
    datetime: datetime
    currency: str
    impact: str
    title: str
    country: str | None = None
    forecast: str | None = None
    previous: str | None = None
    actual: str | None = None


@router.post("/events")
def add_events(events: list[EventIn], db: Session = Depends(get_db),
               actor: str = Depends(operator_actor)):
    """Add or update calendar events by hand (provider 'manual'). Times need a UTC offset."""
    if any(e.datetime.tzinfo is None for e in events):
        raise HTTPException(422, "every datetime needs a UTC offset, e.g. +00:00")
    parsed = [CalendarEvent(
        provider_event_id=e.event_id or f"{e.title}|{e.currency}|{e.datetime.isoformat()}"[:100],
        title=e.title, currency=e.currency, country=e.country, impact=e.impact,
        scheduled_at=e.datetime, forecast=e.forecast, previous=e.previous, actual=e.actual)
        for e in events]
    counts = news.upsert(db, "manual", parsed)
    audit(db, AuditCategory.NEWS, "api", "calendar_imported",
          f"{len(parsed)} manual events: {counts}", actor=actor, **counts)
    db.commit()
    return counts
