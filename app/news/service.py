"""Store calendar events and answer blackout / upcoming-event questions.

    python -m app.news.service            # refresh from the configured provider once

* Events are upserted by (provider, provider_event_id): a rescheduled time, new forecast or
  released actual updates the stored row. All times are UTC.
* Blackout: a HIGH-impact event blocks new entries on the instruments it affects from
  `before` minutes ahead until `after` minutes past its scheduled time (see classify.window).
  Open positions are unaffected: the trade monitor keeps protecting them.
"""

import logging
import sys
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain import AuditCategory, NewsImpact, Severity
from app.models import NewsEvent
from app.news import classify
from app.news.interfaces import BlackoutDecision, CalendarEvent, NewsProvider
from app.services.reporting import audit

log = logging.getLogger(__name__)

MAX_WINDOW = timedelta(minutes=240)   # widest before/after we ever search


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def upsert(db: Session, provider: str, events: list[CalendarEvent]) -> dict:
    counts = {"inserted": 0, "updated": 0, "unchanged": 0}
    for ev in events:
        values = {
            "title": ev.title[:200], "currency": (ev.currency or "").upper()[:3] or None,
            "country": ev.country, "impact": classify.impact(ev.impact),
            "category": ev.category or classify.category(ev.title),
            "scheduled_at": _utc(ev.scheduled_at), "forecast": ev.forecast,
            "previous": ev.previous, "actual": ev.actual,
            "affected_instruments": classify.affected_instruments(ev.currency, ev.title,
                                                                  list(ev.instruments)),
            "raw": ev.raw or {},
        }
        row = db.scalar(select(NewsEvent).where(
            NewsEvent.provider == provider, NewsEvent.provider_event_id == ev.provider_event_id))
        if row is None:
            db.add(NewsEvent(provider=provider, provider_event_id=ev.provider_event_id, **values))
            counts["inserted"] += 1
            continue
        changed = {k: v for k, v in values.items()
                   if (_utc(getattr(row, k)) if k == "scheduled_at" else getattr(row, k)) != v}
        if changed:
            for k, v in changed.items():
                setattr(row, k, v)
            counts["updated"] += 1
        else:
            counts["unchanged"] += 1
    db.flush()
    return counts


def refresh(db: Session, provider: NewsProvider, now: datetime | None = None,
            days_back: int = 1, days_ahead: int = 35) -> dict:
    now = now or datetime.now(UTC)
    events = provider.fetch_calendar(now - timedelta(days=days_back),
                                     now + timedelta(days=days_ahead))
    counts = upsert(db, provider.name, events)
    audit(db, AuditCategory.NEWS, f"news:{provider.name}", "calendar_refreshed",
          f"{len(events)} events from {provider.name}: {counts}", Severity.DEBUG, **counts)
    db.commit()
    return counts


def blackout(db: Session, instrument: str, at: datetime, before_min: int,
             after_min: int) -> BlackoutDecision:
    at = _utc(at)
    rows = db.scalars(select(NewsEvent).where(
        NewsEvent.impact == NewsImpact.HIGH,
        NewsEvent.scheduled_at.between(at - MAX_WINDOW, at + MAX_WINDOW))
        .order_by(NewsEvent.scheduled_at)).all()
    for e in rows:
        affected = e.affected_instruments or classify.affected_instruments(e.currency, e.title)
        if instrument not in affected:
            continue
        b, a = classify.window(e.category, before_min, after_min)
        t = _utc(e.scheduled_at)
        if t - timedelta(minutes=b) <= at <= t + timedelta(minutes=a):
            when = "in" if at < t else "since"
            mins = abs(int((t - at).total_seconds() // 60))
            return BlackoutDecision(
                True, e.id, e.title, t, (b, a),
                f"news blackout: {e.title} ({e.currency}) at {t:%H:%M} UTC - {when} {mins} min; "
                f"window {b} min before / {a} min after")
    return BlackoutDecision(False)


def upcoming(db: Session, now: datetime, hours: int = 48,
             min_impact: NewsImpact = NewsImpact.MEDIUM,
             instrument: str | None = None) -> list[NewsEvent]:
    levels = {NewsImpact.LOW: 0, NewsImpact.MEDIUM: 1, NewsImpact.HIGH: 2}
    rows = db.scalars(select(NewsEvent).where(
        NewsEvent.scheduled_at.between(_utc(now) - timedelta(hours=1),
                                       _utc(now) + timedelta(hours=hours)))
        .order_by(NewsEvent.scheduled_at)).all()
    return [e for e in rows if levels[e.impact] >= levels[min_impact]
            and (instrument is None or instrument in (e.affected_instruments or []))]


def context(db: Session, instrument: str, now: datetime, before_min: int,
            after_min: int) -> dict:
    """Volatility context for a decision: blackout state and the nearest high-impact events."""
    nxt = next((e for e in upcoming(db, now, 72, NewsImpact.HIGH, instrument)
                if _utc(e.scheduled_at) >= _utc(now)), None)
    b = blackout(db, instrument, now, before_min, after_min)
    return {
        "in_blackout": b.blocked, "blackout_reason": b.reason,
        "next_high_impact": None if nxt is None else {
            "title": nxt.title, "currency": nxt.currency, "category": nxt.category,
            "at": _utc(nxt.scheduled_at).isoformat(),
            "minutes_away": int((_utc(nxt.scheduled_at) - _utc(now)).total_seconds() // 60)},
    }


def provider_from_settings(settings) -> NewsProvider | None:
    """NEWS_PROVIDER: official (US agency schedules), csv, or both: official,csv."""
    names = [n.strip().lower() for n in (settings.news_provider or "").split(",") if n.strip()]
    if not names:
        return None
    providers = []
    for name in names:
        if name == "csv":
            from app.news.providers.csv_file import CsvCalendarProvider
            providers.append(CsvCalendarProvider(settings.news_csv_path))
        elif name in ("official", "official_us"):
            from app.news.providers.official_us import OfficialUsCalendarProvider
            providers.append(OfficialUsCalendarProvider())
        else:
            raise ValueError(f"unknown NEWS_PROVIDER {name!r}")
    if len(providers) == 1:
        return providers[0]
    from app.news.providers.official_us import CompositeProvider
    return CompositeProvider(providers)


if __name__ == "__main__":
    from app.core.config import get_settings
    from app.db.session import SessionLocal

    logging.basicConfig(level=logging.INFO)
    prov = provider_from_settings(get_settings())
    if prov is None:
        print("NEWS_PROVIDER is not set")
        sys.exit(2)
    with SessionLocal() as session:
        print(refresh(session, prov))
