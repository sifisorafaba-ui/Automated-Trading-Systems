"""(2) News Service — economic calendar and headlines from an AUTHORISED provider.

Investing.com does not publish an open API; use a licensed feed (Investing.com data licence or
an alternative provider) behind this interface. No scraping. The news service never places
trades: it only answers "is this instrument in a blackout window?" and supplies context.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from app.domain import CanonicalInstrument, NewsImpact


@dataclass(frozen=True)
class CalendarEvent:
    provider_event_id: str
    title: str
    currency: str | None
    country: str | None
    impact: NewsImpact
    scheduled_at: datetime  # UTC
    category: str | None
    forecast: str | None = None
    previous: str | None = None
    actual: str | None = None


@dataclass(frozen=True)
class BlackoutDecision:
    blocked: bool
    event_title: str | None = None
    event_time: datetime | None = None
    reason: str | None = None


class NewsProvider(Protocol):
    name: str

    def fetch_calendar(self, start: datetime, end: datetime) -> list[CalendarEvent]: ...


class NewsService(Protocol):
    def refresh(self, start: datetime, end: datetime) -> int: ...
    def affected_instruments(self, event: CalendarEvent) -> list[CanonicalInstrument]: ...
    def blackout(self, instrument: CanonicalInstrument, at: datetime) -> BlackoutDecision: ...
