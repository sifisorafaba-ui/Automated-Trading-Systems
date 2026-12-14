from decimal import Decimal as D

from sqlalchemy import select

from app.domain import Direction, TradeStatus
from app.models import Trade
from tests.test_execution import (
    ON,
    execute,
    monitor,
    world,  # noqa: F401  (fixture)
)
from tests.test_risk_engine import signal


def test_overview(db, client, world):  # noqa: F811
    db.commit()                                   # let the API's session see the switches
    o = client.get("/dashboard/overview").json()
    acc = o["accounts"][0]
    assert acc["broker"] == "EXNESS" and acc["connection"] == "connected"
    assert acc["equity"] == 10012.5 and acc["margin_free"] is not None
    assert o["controls"]["auto_trading"] is True and o["limits"]["approved"] is True
    assert o["portfolio"]["equity"] == 10012.5 and "sessions" in o


def test_market(client, world):  # noqa: F811
    m = client.get("/dashboard/market").json()
    gold = next(i for i in m["instruments"] if i["instrument"] == "XAUUSD")
    b = gold["brokers"][0]
    assert b["symbol"] == "XAUUSDm" and b["price"] is not None
    assert set(b["biases"]) == {"D1", "H4", "H1", "M15", "M5"}
    assert b["htf"] in {"bullish", "bearish", "neutral"} and "news" in gold


def test_open_and_closed_trades_and_performance(db, client, world):  # noqa: F811
    t1 = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    world["fake"].bid, world["fake"].ask = 2655.0, 2655.3
    monitor(db, world)
    open_ = client.get("/trades", params={"status": "open"}).json()
    assert len(open_) == 1 and open_[0]["symbol"] == "XAUUSDm"
    assert open_[0]["current_price"] == "2655.0" and float(open_[0]["floating_pl"]) > 0
    assert open_[0]["stop_verified"] is True

    world["fake"].close(t1.broker_position_ticket, 2680.0, reason=5)
    monitor(db, world)
    world["fake"].bid, world["fake"].ask = 2650.10, 2650.40   # back to the signal's prices
    t2 = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    world["fake"].close(t2.broker_position_ticket, 2640.0, reason=4)
    monitor(db, world)
    closed = client.get("/trades", params={"status": "closed"}).json()
    assert {c["close_reason"] for c in closed} == {"take_profit", "stop_loss"}
    perf = client.get("/trades/performance").json()
    o = perf["overall"]
    assert (o["trades"], o["wins"], o["losses"]) == (2, 1, 1) and o["win_rate"] == 0.5
    assert o["profit_factor"] > 2 and perf["by_instrument"]["XAUUSD"]["trades"] == 2
    assert len(perf["equity_curve"]) == 2
    assert db.scalar(select(Trade).where(Trade.status == TradeStatus.CLOSED)) is not None
    assert t1.direction is Direction.BUY and ON.trading_enabled and D(1)


def test_system_status_and_audit(client, world):  # noqa: F811
    s = client.get("/system/status").json()
    w = s["workers"][0]
    assert w["broker"] == "EXNESS" and w["connection"] == "connected"
    assert s["data"][0]["last_m5"] is not None
    log = client.get("/audit", params={"limit": 5}).json()
    assert log and all(e["severity"] != "debug" for e in log)
