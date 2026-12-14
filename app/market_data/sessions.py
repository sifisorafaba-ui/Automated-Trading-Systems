"""Trading sessions in their local time zones, so daylight-saving shifts are handled.

The MT5 Python API exposes no session schedule, so sessions are configuration. Times are the
conventional ones; adjust SESSIONS if your strategy uses different windows.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pandas as pd


@dataclass(frozen=True)
class Session:
    name: str
    tz: str
    start: time
    end: time


SESSIONS: dict[str, Session] = {
    "asia": Session("asia", "Asia/Tokyo", time(9, 0), time(18, 0)),
    "london": Session("london", "Europe/London", time(8, 0), time(17, 0)),
    "new_york": Session("new_york", "America/New_York", time(8, 0), time(17, 0)),
    # US cash equity session: most relevant for US30 / NAS100 opens and closes.
    "us_cash": Session("us_cash", "America/New_York", time(9, 30), time(16, 0)),
}


def window(session: Session, local_day: date) -> tuple[datetime, datetime]:
    tz = ZoneInfo(session.tz)
    start = datetime.combine(local_day, session.start, tz).astimezone(UTC)
    end = datetime.combine(local_day, session.end, tz).astimezone(UTC)
    return start, end


def active_sessions(at: datetime) -> list[str]:
    """Sessions open at `at` (weekdays only)."""
    out = []
    for s in SESSIONS.values():
        local = at.astimezone(ZoneInfo(s.tz))
        if local.weekday() >= 5:
            continue
        start, end = window(s, local.date())
        if start <= at < end:
            out.append(s.name)
    return out


def last_completed_range(frame: pd.DataFrame, session: Session, bar_seconds: int,
                         as_of: pd.Timestamp) -> tuple[float, float, datetime] | None:
    """(high, low, session_end) of the most recent session that had fully finished by the
    close of the `as_of` bar, from bars inside it. None if no such session has data."""
    as_of_close = as_of.to_pydatetime() + timedelta(seconds=bar_seconds)
    local_day = as_of_close.astimezone(ZoneInfo(session.tz)).date()
    for back in range(0, 8):
        day = local_day - timedelta(days=back)
        if day.weekday() >= 5:
            continue
        start, end = window(session, day)
        if end > as_of_close:
            continue
        inside = frame[(frame.index >= start) & (frame.index < end)]
        if len(inside):
            return float(inside["high"].max()), float(inside["low"].min()), end
    return None
