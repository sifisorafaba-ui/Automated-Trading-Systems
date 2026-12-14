"""US economic calendar from the official release schedules of the agencies that publish the data.

These are public-domain schedules the agencies publish for anyone to subscribe to, so they need
no licence and involve no third-party scraping:

* BLS (Bureau of Labor Statistics) iCalendar: Employment Situation (NFP), CPI, PPI, JOLTS, ...
* BEA (Bureau of Economic Analysis) iCalendar: GDP, Personal Income and Outlays (PCE), trade.
* Census Bureau economic indicator calendar: retail sales, durable goods, housing.
* Federal Reserve FOMC meeting calendar: statement 14:00 ET, press conference 14:30 ET,
  minutes three weeks later at 14:00 ET.

Only releases that matter for gold and US indices are kept, with a curated impact (HIGH blocks
entries; MEDIUM is shown only). Not covered: ISM PMIs, consumer sentiment, ADP, jobless claims
and speeches (private or unscheduled sources). Add those through the CSV provider if wanted:
NEWS_PROVIDER=official,csv.

Politeness and robustness: each source is downloaded at most every OFFICIAL_FETCH_HOURS and
cached under data/news_cache. A source that fails falls back to its cached copy (up to
MAX_CACHE_AGE old), so one agency's hiccup does not trip the stale-calendar safety block.
"""

import logging
import re
import time
import urllib.request
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

from app.news.interfaces import CalendarEvent

log = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")
OFFICIAL_FETCH_HOURS = 6
MAX_CACHE_AGE = timedelta(days=7)
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) economic-calendar-sync/1.0",
           "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}

SOURCES = {
    "bls": "https://www.bls.gov/schedule/news_release/bls.ics",
    "bea": "https://www.bea.gov/news/schedule/ics/online-calendar-subscription.ics",
    "census": "https://www.census.gov/economic-indicators/calendar-listview.html",
    "fomc": "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm",
    # Per-release BLS pages list the coming year before the iCalendar file does.
    "bls_empsit": "https://www.bls.gov/schedule/news_release/empsit.htm",
    "bls_cpi": "https://www.bls.gov/schedule/news_release/cpi.htm",
    "bls_ppi": "https://www.bls.gov/schedule/news_release/ppi.htm",
    "bls_jolts": "https://www.bls.gov/schedule/news_release/jolts.htm",
}
BLS_PAGES = {"bls_empsit": "Employment Situation", "bls_cpi": "Consumer Price Index",
             "bls_ppi": "Producer Price Index", "bls_jolts": "Job Openings and Labor Turnover"}

# (pattern on the agency's title, display title, impact). First match wins; others dropped.
RELEASES: dict[str, list[tuple[str, str, str]]] = {
    "bls": [
        (r"^Employment Situation\b(?! of)", "Non-Farm Payrolls (Employment Situation)", "high"),
        (r"^Consumer Price Index", "CPI (Consumer Price Index)", "high"),
        (r"^Producer Price Index", "PPI (Producer Price Index)", "high"),
        (r"^Job Openings and Labor Turnover", "JOLTS Job Openings", "medium"),
        (r"^Employment Cost Index", "Employment Cost Index", "medium"),
        (r"^U\.S\. Import and Export Price", "Import and Export Prices", "medium"),
        (r"^Productivity and Costs$|^Productivity and Costs \(", "Productivity and Costs",
         "medium"),
    ],
    "bea": [
        (r"^GDP \(Advance", "GDP Advance Estimate", "high"),
        (r"^GDP \(Second", "GDP Second Estimate", "high"),
        (r"^GDP \(Third", "GDP Third Estimate", "high"),
        (r"^Gross Domestic Product(?! by)", "GDP", "high"),
        (r"^Personal Income and Outlays", "PCE Price Index (Personal Income and Outlays)",
         "high"),
        (r"^U\.S\. International Trade in Goods and Services", "Trade Balance", "medium"),
    ],
    "census": [
        (r"^Advance Monthly Sales for Retail", "Retail Sales", "high"),
        (r"^Advance Report on Durable Goods", "Durable Goods Orders", "medium"),
        (r"^New Residential Construction", "Housing Starts", "medium"),
        (r"^New Residential Sales", "New Home Sales", "medium"),
    ],
}

_MONTHS = {m: i for i, m in enumerate(["january", "february", "march", "april", "may", "june",
                                       "july", "august", "september", "october", "november",
                                       "december"], start=1)}
_MON3 = {k[:3]: v for k, v in _MONTHS.items()}


# ---- parsing (pure functions, tested offline) ------------------------------------------------
def _match(source: str, title: str) -> tuple[str, str] | None:
    for pat, name, impact in RELEASES[source]:
        if re.search(pat, title.strip()):
            return name, impact
    return None


def _ics_events(text: str) -> list[dict]:
    text = re.sub(r"\r?\n[ \t]", "", text)                   # unfold continuation lines
    out = []
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S):
        ev = {}
        for line in block.strip().splitlines():
            key, _, value = line.partition(":")
            name, *params = key.split(";")
            ev[name.upper()] = (value.strip(), params)
        out.append(ev)
    return out


def _ics_time(value: str, params: list[str]) -> datetime:
    if value.endswith("Z"):
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    tz = next((p.split("=", 1)[1] for p in params if p.upper().startswith("TZID=")), "")
    zone = ET if ("eastern" in tz.lower() or "new_york" in tz.lower() or not tz) else ZoneInfo(tz)
    fmt = "%Y%m%dT%H%M%S" if "T" in value else "%Y%m%d"
    return datetime.strptime(value, fmt).replace(tzinfo=zone).astimezone(UTC)


def parse_ics(source: str, text: str) -> list[CalendarEvent]:
    out = []
    for ev in _ics_events(text):
        title = ev.get("SUMMARY", ("", []))[0].replace("\\,", ",").replace("\\;", ";")
        hit = _match(source, title)
        if not hit or "DTSTART" not in ev:
            continue
        name, impact = hit
        when = _ics_time(*ev["DTSTART"])
        uid = (f"{name}:{when.astimezone(ET):%Y%m%d}" if source == "bls"
               else ev.get("UID", (f"{title}-{when:%Y%m%d%H%M}", []))[0])
        out.append(CalendarEvent(
            provider_event_id=f"{source}:{uid}", title=name, currency="USD", country="US",
            impact=impact, scheduled_at=when, raw={"source": source, "agency_title": title}))
    return out


def parse_bls_release_page(agency_title: str, text: str) -> list[CalendarEvent]:
    """Rows of a BLS 'Schedule of Releases' table: reference month, 'Jan. 08, 2027', '08:30 AM'."""
    hit = _match("bls", agency_title)
    if not hit:
        return []
    name, impact = hit
    out = []
    for mon, day, year, hh, mm, ampm in re.findall(
            r"<td>\s*([A-Za-z]{3,9})\.?\s+(\d{1,2}),\s+(\d{4})\s*</td>\s*"
            r"<td>\s*(\d{1,2}):(\d{2})\s*([AP]M)\s*</td>", text):
        month = _MON3.get(mon[:3].lower())
        if month is None:
            continue
        hour = int(hh) % 12 + (12 if ampm == "PM" else 0)
        when = datetime(int(year), month, int(day), hour, int(mm), tzinfo=ET).astimezone(UTC)
        out.append(CalendarEvent(
            provider_event_id=f"bls:{name}:{when.astimezone(ET):%Y%m%d}", title=name,
            currency="USD", country="US", impact=impact, scheduled_at=when,
            raw={"source": "bls_release_page", "agency_title": agency_title}))
    return out


def parse_census(text: str) -> list[CalendarEvent]:
    out = []
    rows = re.findall(r'<a href="[^"]*">([^<]+)</a></td>\s*<td sorttable_customkey="(\d{12})"',
                      text)
    for title, key in rows:
        hit = _match("census", title)
        if not hit:
            continue
        name, impact = hit
        when = datetime.strptime(key, "%Y%m%d%H%M").replace(tzinfo=ET).astimezone(UTC)
        out.append(CalendarEvent(
            provider_event_id=f"census:{name}:{key}", title=name, currency="USD", country="US",
            impact=impact, scheduled_at=when, raw={"source": "census", "agency_title": title}))
    return out


def _fomc_decision_day(year: int, month_txt: str, days_txt: str) -> date | None:
    if not re.match(r"^\s*\d{1,2}\s*-\s*\d{1,2}\*?\s*$", days_txt):
        return None                                    # notation votes, unscheduled, ...
    months = [m.strip().lower() for m in month_txt.split("/")]
    last_month = months[-1]
    month = _MONTHS.get(last_month) or _MON3.get(last_month[:3])
    if month is None:
        return None
    end_day = int(days_txt.split("-")[1].strip().rstrip("*"))
    return date(year, month, end_day)


def parse_fomc(text: str) -> list[CalendarEvent]:
    out = []
    parts = re.split(r"(\d{4}) FOMC Meetings", text)
    for i in range(1, len(parts) - 1, 2):
        year = int(parts[i])
        for month_txt, days_txt in re.findall(
                r'fomc-meeting__month[^>]*>(?:<strong>)?([^<]+)<.*?fomc-meeting__date[^>]*>([^<]+)<',
                parts[i + 1], re.S):
            day = _fomc_decision_day(year, month_txt, days_txt.strip())
            if day is None:
                continue
            sep = days_txt.strip().endswith("*")
            for kind, title, at in (
                    ("statement", "FOMC Statement and Rate Decision", dtime(14, 0)),
                    ("press", "FOMC Press Conference", dtime(14, 30)),
                    ("minutes", "FOMC Minutes", dtime(14, 0))):
                d = day + timedelta(days=21) if kind == "minutes" else day
                when = datetime.combine(d, at, ET).astimezone(UTC)
                out.append(CalendarEvent(
                    provider_event_id=f"fomc:{day.isoformat()}:{kind}",
                    title=title + (" (with projections)" if sep and kind == "statement" else ""),
                    currency="USD", country="US", impact="high", scheduled_at=when,
                    category="rates" if kind == "statement" else "central_bank",
                    raw={"source": "fomc", "meeting_end": day.isoformat()}))
    return out


PARSERS: dict[str, Callable[[str], list[CalendarEvent]]] = {
    "bls": lambda t: parse_ics("bls", t),
    "bea": lambda t: parse_ics("bea", t),
    "census": parse_census,
    "fomc": parse_fomc,
    **{k: (lambda t, title=v: parse_bls_release_page(title, t)) for k, v in BLS_PAGES.items()},
}


# ---- provider ---------------------------------------------------------------------------------
class OfficialUsCalendarProvider:
    name = "official_us"

    def __init__(self, cache_dir: str | Path = "data/news_cache",
                 fetch: Callable[[str], str] | None = None, clock=time.time):
        self.cache = Path(cache_dir)
        self._fetch = fetch or self._download
        self._clock = clock

    @staticmethod
    def _download(url: str) -> str:
        time.sleep(1.5)                     # be gentle: these servers rate-limit scripts
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read().decode("utf-8", "replace")

    def _source_text(self, key: str) -> str:
        path = self.cache / f"{key}.txt"
        age = self._clock() - path.stat().st_mtime if path.exists() else None
        if age is not None and age < OFFICIAL_FETCH_HOURS * 3600:
            return path.read_text(encoding="utf-8")
        try:
            text = self._fetch(SOURCES[key])
            if not PARSERS[key](text) and path.exists():
                raise ValueError("no events parsed: format changed or empty response")
            self.cache.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            return text
        except Exception as exc:
            if age is not None and age < MAX_CACHE_AGE.total_seconds():
                log.warning("%s calendar fetch failed (%s); using cache %.1f h old", key, exc,
                            age / 3600)
                return path.read_text(encoding="utf-8")
            raise RuntimeError(f"{key} calendar unavailable and no recent cache: {exc}") from exc

    def fetch_calendar(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        events, errors = [], []
        for key in SOURCES:
            try:
                events += PARSERS[key](self._source_text(key))
            except Exception as exc:
                errors.append(str(exc))
        if errors and not events:
            raise RuntimeError("; ".join(errors))
        if errors:              # partial calendar is still better than none; report it loudly
            log.error("economic calendar incomplete: %s", "; ".join(errors))
            if len(errors) > len(SOURCES) // 2:
                raise RuntimeError("; ".join(errors))
        unique = {e.provider_event_id: e for e in events}     # ICS and release pages overlap
        return [e for e in unique.values() if start <= e.scheduled_at <= end]


class CompositeProvider:
    """Several providers merged, e.g. NEWS_PROVIDER=official,csv."""

    def __init__(self, providers: list):
        self.providers = providers
        self.name = "+".join(p.name for p in providers)

    def fetch_calendar(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        out = []
        for p in self.providers:
            out += [CalendarEvent(**{**e.__dict__,
                                     "provider_event_id": f"{p.name}:{e.provider_event_id}"})
                    for e in p.fetch_calendar(start, end)]
        return out
