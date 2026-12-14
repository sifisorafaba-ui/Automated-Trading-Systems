from datetime import timedelta

from sqlalchemy import func, select

from app.analysis import engine as engine_mod
from app.brokers.worker import BrokerWorker
from app.domain import BrokerCode, ConnectionStatus, Timeframe
from app.market_data.rebuild import rebuild
from app.models import (
    AuditEvent,
    Candle,
    MarketAnalysis,
    SupportResistanceZone,
    TradingAccount,
)
from tests.test_worker import exness, make_worker, rcg


def count(db, model, *where):
    return db.scalar(select(func.count()).select_from(model).where(*where))


def test_worker_analyses_every_symbol_and_timeframe(db):
    w = make_worker(BrokerCode.EXNESS, exness())
    assert w.tick() is ConnectionStatus.CONNECTED
    assert count(db, MarketAnalysis) == 3 * len(Timeframe)
    assert count(db, SupportResistanceZone) > 0
    for tf in Timeframe:
        assert count(db, MarketAnalysis, MarketAnalysis.timeframe == tf) == 3

    # Nothing new -> nothing re-analysed.
    w._last_history_sync = None
    w.tick()
    assert count(db, MarketAnalysis) == 3 * len(Timeframe)


def test_new_bar_triggers_new_analysis_only_for_that_timeframe(db):
    fake = exness()
    w = make_worker(BrokerCode.EXNESS, fake)
    w.tick()
    fake.now += timedelta(minutes=5)   # exactly one new M5 bar per symbol
    w._last_history_sync = None
    w.tick()
    db.expire_all()
    assert count(db, MarketAnalysis, MarketAnalysis.timeframe == Timeframe.M5) == 6
    assert count(db, MarketAnalysis, MarketAnalysis.timeframe == Timeframe.H1) == 3


def test_analysis_failure_never_breaks_collection(db, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("bug in analysis")

    monkeypatch.setattr(engine_mod.TechnicalAnalysisEngine, "analyze", boom)
    w = make_worker(BrokerCode.EXNESS, exness())
    assert w.tick() is ConnectionStatus.CONNECTED
    assert count(db, Candle) > 0
    assert count(db, MarketAnalysis) == 0
    assert count(db, AuditEvent, AuditEvent.action == "analysis_failed") == 3 * len(Timeframe)


def test_market_api(db, client):
    make_worker(BrokerCode.EXNESS, exness()).tick()
    acc = db.scalar(select(TradingAccount))

    a = client.get(f"/market/{acc.id}/XAUUSD/analysis").json()
    assert a["symbol"] == "XAUUSDm"
    for tf in Timeframe:
        block = a["timeframes"][tf.value]
        assert block["bias"] in {"bullish", "bearish", "ranging", "neutral"}
        assert block["indicators"]["atr14"] is not None
        assert isinstance(block["zones"], list)

    c = client.get(f"/market/{acc.id}/XAUUSD/candles", params={"timeframe": "M5",
                                                                "limit": 50}).json()
    assert len(c["bars"]) == 50
    assert c["bars"][0]["time"] < c["bars"][-1]["time"]

    q = client.get(f"/market/{acc.id}/US30/quality", params={"timeframe": "H1"}).json()
    from app.brokers.worker import INITIAL_BARS
    assert q["bars"] == INITIAL_BARS[Timeframe.H1]
    assert q["invalid_bars"] == [] and q["misaligned"] == 0

    assert "active" in client.get("/market/sessions").json()
    assert client.get(f"/market/{acc.id}/NAS100/analysis").status_code == 200
    assert client.get("/market/999/NAS100/analysis").status_code == 404


def test_rebuild_only_touches_one_account(db):
    make_worker(BrokerCode.EXNESS, exness()).tick()
    make_worker(BrokerCode.RCG, rcg()).tick()
    ex = db.scalar(select(TradingAccount).where(TradingAccount.login == 12345678))
    before = count(db, Candle)
    counts = rebuild(db, ex.id)
    assert counts["market_data"] > 0
    db.expire_all()
    assert 0 < count(db, Candle) < before          # RCG's bars remain
    assert count(db, AuditEvent, AuditEvent.action == "history_rebuild") == 1


def test_worker_stores_standard_offset_for_dst_broker(db):
    fake = rcg()
    fake.server_offset_min = 180                  # measured in US summer
    fake.now = fake.now.replace(month=7, day=15)
    w: BrokerWorker = make_worker(BrokerCode.RCG, fake)
    assert w.tick() is ConnectionStatus.CONNECTED
    acc = db.scalar(select(TradingAccount).where(TradingAccount.login == 555001))
    assert acc.server_utc_offset_min == 120       # standard (winter) offset
