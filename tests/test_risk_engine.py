"""Risk gates against the simulated Exness account.

Numbers: equity 10,012.50 (the fake), gold contract 100 per lot, BUY at the ask 2650.40 with
stop 2640 -> 1 lot loses 1,040 -> 1% budget 100.125 -> 0.09 lots risking 93.60.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select, update

from app.brokers.mt5_adapter import MT5Adapter
from app.core.config import Settings
from app.domain import (
    Bias,
    BrokerCode,
    Direction,
    NewsImpact,
    ReservationStatus,
    SignalStatus,
    Timeframe,
    TradeStatus,
)
from app.models import (
    AccountSnapshot,
    AuditEvent,
    BrokerSymbol,
    NewsEvent,
    RiskReservation,
    RiskSetting,
    StrategySetting,
    Trade,
    TradingAccount,
    TradingControl,
    TradingSignal,
)
from app.risk.engine import RiskEngine, activate, release, release_stale
from tests.test_worker import exness, make_worker

SETTINGS = Settings(_env_file=None)


@pytest.fixture()
def world(db):
    fake = exness()
    w = make_worker(BrokerCode.EXNESS, fake)
    w.tick()
    acc = db.scalar(select(TradingAccount))
    adapter = MT5Adapter(fake, "x", clock=lambda: fake.now.timestamp())
    adapter.connect()
    return {"fake": fake, "acc": acc, "adapter": adapter, "worker": w, "n": 0}


def signal(db, w, symbol="XAUUSDm", direction=Direction.BUY, entry="2650.40", stop="2640",
           tp="2680", age_min=0):
    fake, acc = w["fake"], w["acc"]
    bs = db.scalar(select(BrokerSymbol).where(BrokerSymbol.symbol == symbol))
    w["n"] += 1
    sig = TradingSignal(
        signal_uid=f"test-{w['n']}", strategy_setting_id=db.scalar(select(StrategySetting.id)),
        account_id=acc.id, instrument_id=bs.instrument_id, broker_symbol_id=bs.id,
        direction=direction, setup_type="bos_retest", trigger_timeframe=Timeframe.M5,
        trigger_bar_time=fake.now - timedelta(minutes=5 + age_min), d1_bias=Bias.BULLISH,
        h4_bias=Bias.BULLISH, h1_bias=Bias.BULLISH, entry_price=D(entry), stop_loss=D(stop),
        take_profit=D(tp), risk_reward=D("2.85"), status=SignalStatus.CONFIRMED)
    db.add(sig)
    db.flush()
    return sig


def evaluate(db, w, sig, mode="shadow", settings=SETTINGS):
    return RiskEngine(settings).evaluate(db, sig, w["adapter"], mode, w["fake"].now)


def go_live(db):
    """Everything an operator would switch on before enforcing."""
    db.execute(update(TradingControl).values(auto_trading_enabled=True))
    db.execute(update(TradingAccount).values(trading_enabled=True))
    db.execute(update(BrokerSymbol).values(trading_enabled=True))
    db.execute(update(RiskSetting).values(approved=True))
    db.flush()


# ---- shadow and enforce ------------------------------------------------------------------
def test_shadow_sizes_and_reports_without_reserving(db, world):
    d = evaluate(db, world, signal(db, world))
    assert d.approved and d.mode == "shadow"
    assert d.volume == D("0.09") and d.risk_amount == D("93.60")
    assert d.risk_pct_of_equity == D("0.9348")
    assert d.reservation_id is None
    assert set(d.checks) == {"controls", "settings_approved", "signal_state", "arbitration",
                             "quote_fresh", "news_blackout",
                             "spread", "price_vs_levels", "risk_reward", "sizing",
                             "open_trades", "consecutive_losses", "daily_loss", "drawdown",
                             "portfolio_risk", "correlation", "margin"}
    assert d.checks["controls"] == {"passed": False, "enforced": False,
                                    "reason": d.checks["controls"]["reason"]}
    assert "automated trading is off" in d.checks["controls"]["reason"]
    db.flush()
    assert db.scalar(select(AuditEvent).where(AuditEvent.action == "risk_approved"))


def test_same_signal_is_decided_once_per_mode(db, world):
    sig = signal(db, world)
    assert evaluate(db, world, sig).id == evaluate(db, world, sig).id


def test_enforce_blocks_while_controls_are_off(db, world):
    d = evaluate(db, world, signal(db, world), "enforce")
    assert not d.approved and d.rejected_by == "controls"


def test_enforce_reserves_risk_atomically(db, world):
    go_live(db)
    d = evaluate(db, world, signal(db, world), "enforce")
    assert d.approved and d.reservation_id
    r = db.get(RiskReservation, d.reservation_id)
    assert (r.status, r.risk_amount) == (ReservationStatus.RESERVED, D("93.60"))


def test_unapproved_limits_block_enforcement(db, world):
    go_live(db)
    db.execute(update(RiskSetting).values(approved=False))
    d = evaluate(db, world, signal(db, world), "enforce")
    assert d.rejected_by == "settings_approved"


# ---- individual gates --------------------------------------------------------------------
def test_one_trade_per_instrument(db, world):
    go_live(db)
    assert evaluate(db, world, signal(db, world), "enforce").approved
    d = evaluate(db, world, signal(db, world), "enforce")
    assert d.rejected_by == "open_trades" and "XAUUSD" in d.reason


def test_correlated_indices_are_capped(db, world):
    go_live(db)
    world["fake"].symbols["US30m"] = world["fake"].symbols["US30m"]._replace(
        trade_contract_size=100.0)
    first = evaluate(db, world, signal(db, world, "US30m"), "enforce")
    assert first.approved
    tight = Settings(_env_file=None, max_correlated_risk_pct=1.5)
    d = evaluate(db, world, signal(db, world, "USTECm"), "enforce", tight)
    assert d.rejected_by == "correlation" and "us_indices BUY" in d.reason
    # the opposite direction is not correlated exposure
    sell = signal(db, world, "USTECm", Direction.SELL, entry="2650.10", stop="2660", tp="2620")
    assert evaluate(db, world, sell, "enforce", tight).rejected_by != "correlation"


def test_portfolio_open_risk_cap(db, world):
    go_live(db)
    db.execute(update(RiskSetting).values(max_combined_open_risk_pct=D("1.5")))
    assert evaluate(db, world, signal(db, world), "enforce").approved          # 0.93%
    d = evaluate(db, world, signal(db, world, "US30m"), "enforce")             # +0.93%
    assert d.rejected_by == "portfolio_risk"


def test_daily_loss_limit(db, world):
    acc = world["acc"]
    db.add(AccountSnapshot(account_id=acc.id, taken_at=world["fake"].now - timedelta(days=1),
                           balance=D(11000), equity=D(11000), margin=0, margin_free=D(11000),
                           profit=0))
    db.flush()
    d = evaluate(db, world, signal(db, world))
    assert d.rejected_by == "daily_loss" and "8.98%" in d.reason


def test_drawdown_limit(db, world):
    acc, now = world["acc"], world["fake"].now
    for days, eq in ((5, 12000), (1, 10012.5)):
        db.add(AccountSnapshot(account_id=acc.id, taken_at=now - timedelta(days=days),
                               balance=D(eq), equity=D(str(eq)), margin=0,
                               margin_free=D(str(eq)), profit=0))
    db.flush()
    d = evaluate(db, world, signal(db, world))
    assert d.rejected_by == "drawdown" and "16.56%" in d.reason


def test_consecutive_losses_lockout(db, world):
    acc, now = world["acc"], world["fake"].now
    bs = db.scalar(select(BrokerSymbol).where(BrokerSymbol.symbol == "XAUUSDm"))
    for i in range(3):
        db.add(Trade(account_id=acc.id, broker_id=acc.broker_id, instrument_id=bs.instrument_id,
                     broker_symbol_id=bs.id, direction=Direction.BUY, volume=D("0.1"),
                     requested_price=D(2650), stop_loss=D(2640), initial_stop_loss=D(2640),
                     planned_risk_amount=D(100), planned_risk_pct=D(1),
                     status=TradeStatus.CLOSED, realized_pnl=D(-100),
                     closed_at=now - timedelta(hours=i + 1)))
    db.flush()
    d = evaluate(db, world, signal(db, world))
    assert d.rejected_by == "consecutive_losses"


def test_news_blackout(db, world):
    db.add(NewsEvent(provider="test", provider_event_id="nfp", title="Non-Farm Payrolls",
                     currency="USD", impact=NewsImpact.HIGH,
                     scheduled_at=world["fake"].now + timedelta(minutes=10)))
    db.flush()
    d = evaluate(db, world, signal(db, world))
    assert d.rejected_by == "news_blackout" and "Non-Farm Payrolls" in d.reason


def test_spread_limit(db, world):
    db.execute(update(BrokerSymbol).values(max_spread_points=10))   # live spread is 30
    d = evaluate(db, world, signal(db, world))
    assert d.rejected_by == "spread"


def test_spread_is_compared_with_what_is_usual(db, world):
    """No limit set: refuse above 3 x the symbol's own median (20 points on the bars)."""
    fake = world["fake"]
    fake.ask = fake.bid + 0.60
    assert evaluate(db, world, signal(db, world)).checks["spread"]["passed"]
    fake.ask = fake.bid + 0.61
    d = evaluate(db, world, signal(db, world))
    assert d.rejected_by == "spread" and "usual 20" in d.checks["spread"]["note"]
    off = SETTINGS.model_copy(update={"risk_max_spread_mult": 0})
    assert evaluate(db, world, signal(db, world), settings=off).checks["spread"]["passed"]


def test_price_drift_reduces_live_rr(db, world):
    world["fake"].bid, world["fake"].ask = 2659.7, 2660.0     # R:R now (2680-2660)/20 = 1.0
    d = evaluate(db, world, signal(db, world))
    assert d.rejected_by == "risk_reward" and "1.00" in d.reason


def test_price_through_the_stop(db, world):
    world["fake"].bid, world["fake"].ask = 2638.7, 2639.0
    d = evaluate(db, world, signal(db, world))
    assert d.rejected_by == "price_vs_levels"


def test_stale_signal(db, world):
    d = evaluate(db, world, signal(db, world, age_min=30))
    assert d.rejected_by == "signal_state"


def test_margin_limit(db, world):
    d = evaluate(db, world, signal(db, world),
                 settings=Settings(_env_file=None, max_margin_usage_pct=1))
    assert d.rejected_by == "margin"


def test_minimum_volume_over_budget(db, world):
    d = evaluate(db, world, signal(db, world, stop="1000", tp="9999"))   # huge stop
    assert d.rejected_by == "sizing" and "minimum volume" in d.reason


# ---- reservation lifecycle ---------------------------------------------------------------
def test_reservation_lifecycle(db, world):
    go_live(db)
    d = evaluate(db, world, signal(db, world), "enforce")
    activate(db, d.reservation_id, trade_id=None)
    assert db.get(RiskReservation, d.reservation_id).status is ReservationStatus.ACTIVE
    release(db, d.reservation_id, "closed")
    db.expire_all()
    assert db.get(RiskReservation, d.reservation_id).status is ReservationStatus.RELEASED

    d2 = evaluate(db, world, signal(db, world, "US30m"), "enforce")
    db.commit()
    # created_at comes from the database clock, so "later" is relative to real time
    assert release_stale(db, datetime.now(UTC) + timedelta(days=1), timedelta(minutes=5)) == 1
    assert d2.reservation_id


# ---- worker + API ------------------------------------------------------------------------
def test_worker_shadow_risk_never_breaks_the_cycle(db, world):
    w = world["worker"]
    sig = signal(db, world)
    w._shadow_risk(db, sig)
    db.flush()
    assert db.scalar(select(AuditEvent).where(AuditEvent.action == "risk_approved"))

    def boom(*a):
        raise RuntimeError("terminal hiccup")
    world["fake"].symbol_info_tick = boom
    w._shadow_risk(db, signal(db, world))
    db.flush()
    assert db.scalar(select(AuditEvent).where(AuditEvent.action == "risk_failed"))


def test_risk_api(db, client, world):
    evaluate(db, world, signal(db, world))
    db.commit()
    st = client.get("/risk/status").json()
    assert st["limits"]["approved"] is False and st["limits"]["risk_per_trade_pct"] == 1.0
    assert st["portfolio"]["accounts"][0]["equity"]
    decisions = client.get("/risk/decisions").json()
    assert decisions[0]["volume"] == 0.09 and decisions[0]["mode"] == "shadow"

    bad = client.put("/risk/limits", json={"risk_per_trade_pct": 3})   # > 2% combined cap
    assert bad.status_code == 422
    new = client.put("/risk/limits", json={"max_spread_points": 50},
                     headers={"X-Operator": "tester"}).json()
    assert new["version"] == 2 and new["approved"] is False and new["max_spread_points"] == 50
    ok = client.post(f"/risk/limits/{new['id']}/approve").json()
    assert ok["approved"] is True
    assert client.post("/risk/limits/1/approve").status_code == 404     # old version inactive
