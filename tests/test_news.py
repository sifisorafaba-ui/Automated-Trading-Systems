import threading
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.core.config import Settings
from app.domain import NewsImpact
from app.models import AuditEvent, NewsEvent
from app.news import classify
from app.news import service as news
from app.news.interfaces import CalendarEvent
from app.news.providers.csv_file import CsvCalendarProvider, CsvFormatError, parse

NFP = datetime(2026, 12, 4, 13, 30, tzinfo=UTC)


def ev(title="Non-Farm Payrolls", currency="USD", impact="High", at=NFP, eid="nfp", **kw):
    return CalendarEvent(eid, title, currency, "United States", impact, at, **kw)


# ---- classification ------------------------------------------------------------------------
@pytest.mark.parametrize("raw,expected", [("High", NewsImpact.HIGH), ("3", NewsImpact.HIGH),
                                          ("***", NewsImpact.HIGH), ("bull2", NewsImpact.MEDIUM),
                                          ("low", NewsImpact.LOW), ("???", NewsImpact.MEDIUM)])
def test_impact_normalised(raw, expected):
    assert classify.impact(raw) is expected


@pytest.mark.parametrize("title,cat", [
    ("Fed Interest Rate Decision", "rates"), ("FOMC Press Conference", "central_bank"),
    ("Core CPI (MoM)", "inflation"), ("Non-Farm Payrolls", "employment"),
    ("Initial Jobless Claims", "employment"), ("GDP (QoQ)", "growth"),
    ("Crude Oil Inventories", "other")])
def test_category(title, cat):
    assert classify.category(title) == cat


def test_affected_instruments():
    assert classify.affected_instruments("USD", "CPI") == ["NAS100", "US30", "XAUUSD"]
    assert classify.affected_instruments("EUR", "ECB Rate Decision") == []
    assert classify.affected_instruments("CNY", "Gold Reserves") == ["XAUUSD"]
    assert classify.affected_instruments("EUR", "x", ["US30", "BOGUS"]) == ["US30"]


# ---- CSV ---------------------------------------------------------------------------------
def write(tmp_path, text):
    p = tmp_path / "cal.csv"
    p.write_text(text, encoding="utf-8")
    return p


def test_csv_parses_offsets_timezones_and_tags(tmp_path):
    p = write(tmp_path, "event_id,datetime,timezone,currency,impact,title,instruments\n"
                        "a1,2026-12-04T13:30:00+00:00,,USD,High,Non-Farm Payrolls,\n"
                        ",2026-12-04 08:30,America/New_York,USD,3,CPI (MoM),\n"
                        "c3,2026-12-05T09:00:00+01:00,,EUR,low,German Ifo,XAUUSD|us30\n")
    rows = parse(p)
    assert [r.scheduled_at for r in rows] == [NFP, NFP, datetime(2026, 12, 5, 8, tzinfo=UTC)]
    assert rows[0].provider_event_id == "a1" and len(rows[1].provider_event_id) == 16
    assert rows[2].instruments == ("XAUUSD", "US30")
    assert parse(p)[1].provider_event_id == rows[1].provider_event_id      # stable ids


@pytest.mark.parametrize("text,msg", [
    ("datetime,currency,title\n2026-12-04T13:30:00+00:00,USD,x\n", "missing columns"),
    ("datetime,currency,impact,title\nnot-a-date,USD,High,x\n", "line 2: bad datetime"),
])
def test_csv_errors(tmp_path, text, msg):
    with pytest.raises(CsvFormatError, match=msg):
        parse(write(tmp_path, text))


# ---- storage -------------------------------------------------------------------------------
def test_upsert_inserts_updates_and_classifies(db):
    assert news.upsert(db, "t", [ev()]) == {"inserted": 1, "updated": 0, "unchanged": 0}
    row = db.scalar(select(NewsEvent))
    assert (row.impact, row.category) == (NewsImpact.HIGH, "employment")
    assert row.affected_instruments == ["NAS100", "US30", "XAUUSD"]
    assert news.upsert(db, "t", [ev()])["unchanged"] == 1
    later = NFP + timedelta(minutes=30)
    assert news.upsert(db, "t", [ev(at=later, actual="227K")])["updated"] == 1
    db.refresh(row)
    assert row.actual == "227K" and news._utc(row.scheduled_at) == later


# ---- blackout ------------------------------------------------------------------------------
@pytest.mark.parametrize("minutes,blocked", [(-31, False), (-30, True), (0, True), (45, True),
                                             (46, False)])
def test_employment_blackout_window(db, minutes, blocked):
    news.upsert(db, "t", [ev()])                     # jobs data: 30 before / 45 after
    d = news.blackout(db, "US30", NFP + timedelta(minutes=minutes), 30, 30)
    assert d.blocked is blocked
    if blocked:
        assert d.window_min == (30, 45) and "Non-Farm Payrolls" in d.reason


def test_rate_decisions_block_longer_and_medium_never_blocks(db):
    news.upsert(db, "t", [ev("Fed Interest Rate Decision", eid="fomc"),
                          ev("Pending Home Sales", impact="Medium", eid="phs",
                             at=NFP + timedelta(hours=3))])
    assert news.blackout(db, "XAUUSD", NFP + timedelta(minutes=60), 30, 30).blocked
    assert not news.blackout(db, "XAUUSD", NFP + timedelta(minutes=61), 30, 30).blocked
    assert not news.blackout(db, "XAUUSD", NFP + timedelta(hours=3), 30, 30).blocked


def test_non_usd_event_does_not_block_us_indices(db):
    news.upsert(db, "t", [ev("ECB Interest Rate Decision", currency="EUR", eid="ecb")])
    assert not news.blackout(db, "US30", NFP, 30, 30).blocked


def test_context_reports_next_event(db):
    news.upsert(db, "t", [ev()])
    c = news.context(db, "NAS100", NFP - timedelta(hours=2), 30, 30)
    assert not c["in_blackout"] and c["next_high_impact"]["minutes_away"] == 120


# ---- refresh, worker, stale calendar ----------------------------------------------------
def test_refresh_from_csv_provider(db, tmp_path):
    p = write(tmp_path, "datetime,currency,impact,title\n"
                        f"{NFP.isoformat()},USD,High,Non-Farm Payrolls\n"
                        f"{(NFP + timedelta(days=40)).isoformat()},USD,High,CPI\n")
    counts = news.refresh(db, CsvCalendarProvider(str(p)), now=NFP - timedelta(days=1))
    assert counts["inserted"] == 1                   # the CPI is outside the 35-day window
    assert db.scalar(select(AuditEvent).where(AuditEvent.action == "calendar_refreshed"))


def test_worker_survives_a_broken_feed(db):
    from app.db.session import SessionLocal
    from app.news.worker import run_forever
    stop = threading.Event()
    stop.wait = lambda timeout: stop.set()           # one cycle only
    s = Settings(_env_file=None, news_provider="csv", news_csv_path="C:/no/such/file.csv")
    run_forever(s, SessionLocal, stop)
    db.expire_all()
    assert db.scalar(select(AuditEvent).where(AuditEvent.action == "calendar_refresh_failed"))


def test_supervisor_runs_the_news_worker_only_when_configured(monkeypatch, tmp_path):
    from app.brokers import supervisor
    term = tmp_path / "terminal64.exe"
    term.write_text("")
    for provider, expected in ((None, {"EXNESS"}), ("csv", {"EXNESS", "NEWS"})):
        s = Settings(_env_file=None, exness_mt5_terminal_path=str(term), news_provider=provider)
        monkeypatch.setattr("app.core.config.get_settings", lambda s=s: s)
        assert set(supervisor.worker_commands()) == expected


def test_risk_gate_blocks_on_stale_calendar(db):
    from app.models import Instrument, RiskSetting
    from app.risk.engine import RiskEngine
    inst = db.scalar(select(Instrument))
    limits = db.scalar(select(RiskSetting))
    eng = RiskEngine(Settings(_env_file=None, news_provider="csv", news_csv_path="x"))
    gate = eng._news(db, inst, limits, NFP)
    assert not gate.passed and "stale" in gate.reason and "never" in gate.reason
    news.upsert(db, "csv", [])
    from app.domain import AuditCategory
    from app.services.reporting import audit
    audit(db, AuditCategory.NEWS, "t", "calendar_refreshed", "ok")
    db.commit()
    now = datetime.now(UTC)
    assert eng._news(db, inst, limits, now).passed
    assert not RiskEngine(Settings(_env_file=None))._news(db, inst, limits, NFP).reason


# ---- API -----------------------------------------------------------------------------------
def test_news_api(db, client):
    soon = datetime.now(UTC) + timedelta(hours=2)
    r = client.post("/news/events", json=[{"datetime": soon.isoformat(), "currency": "USD",
                                           "impact": "High", "title": "Core PCE Price Index"}])
    assert r.json()["inserted"] == 1
    up = client.get("/news/upcoming", params={"impact": "high"}).json()
    assert up[0]["title"] == "Core PCE Price Index" and up[0]["category"] == "inflation"
    assert up[0]["at_local"] and up[0]["affected_instruments"] == ["NAS100", "US30", "XAUUSD"]
    st = client.get("/news/status").json()
    nxt = st["instruments"]["XAUUSD"]["next_high_impact"]
    assert nxt["title"] == "Core PCE Price Index" and 115 <= nxt["minutes_away"] <= 120
    naive = client.post("/news/events", json=[{"datetime": "2026-12-20T13:30:00",
                                               "currency": "USD", "impact": "High",
                                               "title": "x"}])
    assert naive.status_code == 422
