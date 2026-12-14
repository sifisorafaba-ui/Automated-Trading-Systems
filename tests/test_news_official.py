"""Official US calendar provider: parsing of each agency's format, caching and fallback."""

import os
import time
from datetime import UTC, datetime, timedelta

import pytest

from app.news import service as news
from app.news.providers import official_us as o

BLS_ICS = (
    "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:abc-1\r\nDTSTART;TZID=US-Eastern:20261204T083000\r\n"
    "SUMMARY:Employment Situation for November 2026\r\nEND:VEVENT\r\n"
    "BEGIN:VEVENT\r\nUID:abc-2\r\nDTSTART;TZID=US-Eastern:20261204T100000\r\n"
    "SUMMARY:Employment Situation of Veterans\r\nEND:VEVENT\r\n"
    "BEGIN:VEVENT\r\nUID:abc-3\r\nDTSTART;TZID=US-Eastern:20270615T083000\r\n"
    "SUMMARY:Consumer Price Index for\r\n  May 2027\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
BEA_ICS = ("BEGIN:VEVENT\r\nSUMMARY:GDP (Advance Estimate)\\, 4th Quarter 2026\r\n"
           "DTSTART:20270128T133000Z\r\nUID:g1\r\nEND:VEVENT\r\n"
           "BEGIN:VEVENT\r\nSUMMARY:Travel and Tourism Satellite Account\r\n"
           "DTSTART:20270128T133000Z\r\nUID:g2\r\nEND:VEVENT\r\n")
BLS_PAGE = ("<tr><td>December 2026</td>\n<td>Jan. 08, 2027</td>\n<td>08:30 AM</td>\n</tr>"
            "<tr><td>May 2027</td>\n<td>Jun. 04, 2027</td>\n<td>08:30 AM</td>\n</tr>")
CENSUS = ('<td height="20"><a href="/retail">Advance Monthly Sales for Retail and Food '
          'Services</a></td> <td sorttable_customkey="202701150830">January 15, 2027</td>'
          '<td height="20"><a href="/x">Quarterly Services Survey</a></td> '
          '<td sorttable_customkey="202701151000">January 15, 2027</td>')
FOMC = ('<h4>2027 FOMC Meetings</h4>'
        '<div class="fomc-meeting__month col"><strong>January</strong></div>'
        '<div class="fomc-meeting__date col">26-27</div>'
        '<div class="fomc-meeting__month col"><strong>Apr/May</strong></div>'
        '<div class="fomc-meeting__date col">30-1*</div>'
        '<div class="fomc-meeting__month col"><strong>August</strong></div>'
        '<div class="fomc-meeting__date col">22 (notation vote)</div>')


def _at(events, title):
    return [e.scheduled_at for e in events if e.title.startswith(title)]


def test_bls_ics_keeps_market_movers_and_converts_eastern_time():
    ev = o.parse_ics("bls", BLS_ICS)
    assert [e.title for e in ev] == ["Non-Farm Payrolls (Employment Situation)",
                                     "CPI (Consumer Price Index)"]
    assert ev[0].scheduled_at == datetime(2026, 12, 4, 13, 30, tzinfo=UTC)    # EST
    assert ev[1].scheduled_at == datetime(2027, 6, 15, 12, 30, tzinfo=UTC)    # EDT, folded line
    assert ev[0].impact == "high" and ev[0].currency == "USD"


def test_bls_release_page_and_ics_share_ids():
    page = o.parse_bls_release_page("Employment Situation", BLS_PAGE)
    assert [e.scheduled_at for e in page] == [datetime(2027, 1, 8, 13, 30, tzinfo=UTC),
                                              datetime(2027, 6, 4, 12, 30, tzinfo=UTC)]
    ics = o.parse_ics("bls", BLS_ICS.replace("20261204T083000", "20270108T083000"))
    assert ics[0].provider_event_id == page[0].provider_event_id


def test_bea_and_census():
    bea = o.parse_ics("bea", BEA_ICS)
    assert [(e.title, e.impact) for e in bea] == [("GDP Advance Estimate", "high")]
    c = o.parse_census(CENSUS)
    assert [(e.title, e.scheduled_at) for e in c] == [
        ("Retail Sales", datetime(2027, 1, 15, 13, 30, tzinfo=UTC))]


def test_fomc_statement_press_conference_and_minutes():
    ev = o.parse_fomc(FOMC)
    assert _at(ev, "FOMC Statement") == [datetime(2027, 1, 27, 19, 0, tzinfo=UTC),
                                         datetime(2027, 5, 1, 18, 0, tzinfo=UTC)]
    assert _at(ev, "FOMC Press Conference")[0] == datetime(2027, 1, 27, 19, 30, tzinfo=UTC)
    assert _at(ev, "FOMC Minutes")[0] == datetime(2027, 2, 17, 19, 0, tzinfo=UTC)
    assert any("projections" in e.title for e in ev)          # the starred meeting
    assert {e.category for e in ev} == {"rates", "central_bank"}
    assert len(ev) == 6                                        # notation vote ignored


SAMPLES = {"bls": BLS_ICS, "bea": BEA_ICS, "census": CENSUS, "fomc": FOMC,
           "bls_empsit": BLS_PAGE, "bls_cpi": "", "bls_ppi": "", "bls_jolts": ""}
WINDOW = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2028, 1, 1, tzinfo=UTC))


def _provider(tmp_path, fetch):
    url_key = {v: k for k, v in o.SOURCES.items()}
    return o.OfficialUsCalendarProvider(tmp_path, fetch=lambda url: fetch(url_key[url]))


def test_provider_merges_sources_dedupes_and_caches(tmp_path):
    calls = []
    p = _provider(tmp_path, lambda k: calls.append(k) or SAMPLES[k])
    ev = p.fetch_calendar(*WINDOW)
    nfp = [e for e in ev if e.title.startswith("Non-Farm")]
    assert len(nfp) == 3                     # Dec 4 (ics) + Jan 8 and Jun 4 (release page)
    assert {"FOMC Minutes", "Retail Sales", "GDP Advance Estimate"} <= {e.title for e in ev}
    n = len(calls)
    p.fetch_calendar(*WINDOW)
    assert len(calls) == n                   # served from the cache within 6 hours


def test_failed_source_falls_back_to_cache_then_gives_up(tmp_path):
    p = _provider(tmp_path, lambda k: SAMPLES[k])
    first = p.fetch_calendar(*WINDOW)
    old = time.time() - 8 * 3600             # cache now stale enough to re-download
    for f in tmp_path.iterdir():
        os.utime(f, (old, old))

    def down(k):
        raise OSError("403 Forbidden")
    assert len(_provider(tmp_path, down).fetch_calendar(*WINDOW)) == len(first)
    ancient = time.time() - 10 * 86400
    for f in tmp_path.iterdir():
        os.utime(f, (ancient, ancient))
    with pytest.raises(RuntimeError):
        _provider(tmp_path, down).fetch_calendar(*WINDOW)


def test_provider_from_settings_accepts_official_and_combinations(tmp_path):
    from app.core.config import get_settings
    s = get_settings()
    assert news.provider_from_settings(s.model_copy(update={"news_provider": "official"})).name \
        == "official_us"
    csv = tmp_path / "cal.csv"
    csv.write_text("datetime,currency,impact,title\n2027-01-05T15:00:00+00:00,USD,high,ISM PMI\n")
    both = news.provider_from_settings(s.model_copy(update={
        "news_provider": "official, csv", "news_csv_path": str(csv)}))
    assert both.name == "official_us+csv"
    both.providers[0] = _provider(tmp_path / "c", lambda k: SAMPLES[k])
    ev = both.fetch_calendar(*WINDOW)
    assert any(e.title == "ISM PMI" and e.provider_event_id.startswith("csv:") for e in ev)
    with pytest.raises(ValueError):
        news.provider_from_settings(s.model_copy(update={"news_provider": "scrape"}))


def test_loaded_calendar_blocks_around_release(db, tmp_path):
    p = _provider(tmp_path, lambda k: SAMPLES[k])
    news.refresh(db, p, now=datetime(2027, 1, 7, tzinfo=UTC), days_ahead=35)
    at = datetime(2027, 1, 8, 13, 10, tzinfo=UTC)          # 20 min before payrolls
    assert news.blackout(db, "NAS100", at, 30, 30).blocked
    assert not news.blackout(db, "NAS100", at - timedelta(hours=2), 30, 30).blocked
