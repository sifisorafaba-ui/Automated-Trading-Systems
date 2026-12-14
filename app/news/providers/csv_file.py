"""Economic calendar from a CSV file you maintain or export from a licensed source.

Columns (header row required; order free; extra columns kept in `raw`):

    event_id      optional; stable id lets a reschedule or a released actual UPDATE the event
    datetime      required; ISO 8601 with a UTC offset, e.g. 2026-12-18T13:30:00+00:00
                  (or a naive time plus a `timezone` column, e.g. America/New_York)
    timezone      optional IANA name used when `datetime` has no offset (default UTC)
    currency      e.g. USD
    country       optional
    impact        high / medium / low (also accepts 3/2/1, ***/**/*)
    title         e.g. Non-Farm Payrolls
    forecast, previous, actual   optional text
    instruments   optional, pipe-separated: XAUUSD|US30|NAS100
"""

import csv
import hashlib
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from app.news.interfaces import CalendarEvent

REQUIRED = {"datetime", "currency", "impact", "title"}


class CsvFormatError(ValueError):
    pass


def _when(row: dict) -> datetime:
    dt = datetime.fromisoformat(row["datetime"].strip())
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo((row.get("timezone") or "UTC").strip() or "UTC"))
    return dt.astimezone(UTC)


def parse(path: str | Path) -> list[CalendarEvent]:
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        missing = REQUIRED - {(h or "").strip().lower() for h in (reader.fieldnames or [])}
        if missing:
            raise CsvFormatError(f"missing columns: {sorted(missing)}")
        out = []
        for n, raw in enumerate(reader, start=2):
            row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items()}
            if not any(row.values()):
                continue
            try:
                when = _when(row)
            except Exception as exc:
                raise CsvFormatError(f"line {n}: bad datetime {row.get('datetime')!r}: {exc}") \
                    from exc
            eid = row.get("event_id") or hashlib.sha1(
                f"{row['title']}|{row['currency']}|{when.isoformat()}".encode()).hexdigest()[:16]
            out.append(CalendarEvent(
                provider_event_id=eid, title=row["title"], currency=row["currency"] or None,
                country=row.get("country") or None, impact=row["impact"], scheduled_at=when,
                forecast=row.get("forecast") or None, previous=row.get("previous") or None,
                actual=row.get("actual") or None,
                instruments=tuple(x.strip().upper() for x in row.get("instruments", "").split("|")
                                  if x.strip()),
                raw={k: v for k, v in row.items() if v}))
        return out


class CsvCalendarProvider:
    name = "csv"

    def __init__(self, path: str | None):
        if not path:
            raise ValueError("NEWS_CSV_PATH is not set")
        self.path = path

    def fetch_calendar(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        return [e for e in parse(self.path) if start <= e.scheduled_at <= end]
