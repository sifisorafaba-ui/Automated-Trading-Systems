"""(2) News Service — economic calendar from an AUTHORISED source.

Investing.com publishes no open API; production use needs an Investing.com data licence or
another licensed calendar provider behind `NewsProvider`. No scraping. The news service never
places trades: it answers "is this instrument in a blackout window?" and supplies context.
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol


@dataclass(frozen=True)
class CalendarEvent:
    provider_event_id: str
    title: str
    currency: str | None
    country: str | None
    impact: str                 # provider's own value; normalised by classify.impact
    scheduled_at: datetime      # UTC
    category: str | None = None
    forecast: str | None = None
    previous: str | None = None
    actual: str | None = None
    instruments: tuple[str, ...] = ()   # provider's own instrument tags, if any
    raw: dict = field(default_factory=dict)


@dataclass(frozen=True)
class BlackoutDecision:
    blocked: bool
    event_id: int | None = None
    event_title: str | None = None
    event_time: datetime | None = None
    window_min: tuple[int, int] | None = None   # (before, after) applied
    reason: str | None = None


class NewsProvider(Protocol):
    name: str

    def fetch_calendar(self, start: datetime, end: datetime) -> list[CalendarEvent]: ...
