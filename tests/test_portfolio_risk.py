"""Combined risk across brokers: like is only added to like, and anything unknown blocks."""
# ruff: noqa: F811  (the `world` fixture is imported)

from datetime import timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select, update

from app.domain import BrokerCode, ReservationStatus
from app.models import (
    AccountSnapshot,
    Broker,
    RiskReservation,
    RiskSetting,
    TradingAccount,
)
from app.risk.engine import portfolio_state
from tests.test_risk_engine import evaluate, go_live, signal, world  # noqa: F401


def other_account(db, w, currency="USD", equity="20000", age_s=10, risk=None, active=True):
    """The other broker's account, as its own worker last saved it."""
    now = w["fake"].now
    acc = TradingAccount(broker_id=db.scalar(select(Broker.id).where(
        Broker.code == BrokerCode.RCG)), login=777, server="RCG-Demo", label="RCG",
        currency=currency, is_active=active, trading_enabled=True)
    db.add(acc)
    db.flush()
    if equity is not None:
        db.add(AccountSnapshot(account_id=acc.id, taken_at=now - timedelta(seconds=age_s),
                               balance=D(equity), equity=D(equity), margin=D(0),
                               margin_free=D(equity), profit=D(0)))
    if risk:
        sig = signal(db, w, "US30m")
        sig.account_id = acc.id
        db.add(RiskReservation(account_id=acc.id, signal_id=sig.id,
                               risk_setting_id=db.scalar(select(RiskSetting.id)),
                               risk_amount=D(risk), risk_pct_of_equity=D("1"),
                               equity_at_reservation=D(equity or "1"),
                               status=ReservationStatus.ACTIVE))
    db.commit()
    return acc


def test_same_currency_is_added_up(db, world):
    go_live(db)
    other_account(db, world, risk="300")
    d = evaluate(db, world, signal(db, world), "enforce")
    c = d.checks["portfolio_risk"]
    assert d.approved and c["open_risk"] == 300
    # (300 + 93.60) / (20000 + 10012.50): both money and equity are summed
    assert c["pct_after"] == pytest.approx(393.60 / 30012.50 * 100, abs=1e-3)


def test_account_limit_uses_the_accounts_own_equity(db, world):
    """1% of the 10,012.50 account, not of the 1,010,012.50 combined."""
    go_live(db)
    other_account(db, world, equity="1000000")
    d = evaluate(db, world, signal(db, world), "enforce")
    assert d.approved and d.risk_amount == D("93.60") and d.risk_pct_of_equity < 1


@pytest.mark.parametrize("kw,words", [
    ({"currency": "ZAR"}, "different currencies"),
    ({"equity": None}, "balance unknown"),
    ({"age_s": 301}, "5 min old"),
    ({"risk": "100", "active": False}, "no longer connected but still has 1 open trade"),
])
def test_anything_unknown_blocks_new_trades(db, world, kw, words):
    go_live(db)
    other_account(db, world, **kw)
    d = evaluate(db, world, signal(db, world), "enforce")
    assert not d.approved and words in d.checks["portfolio_risk"]["reason"]
    assert d.reservation_id is None


def test_retired_account_without_open_trades_does_not_block(db, world):
    go_live(db)
    other_account(db, world, currency="ZAR", age_s=10**6, active=False)
    assert evaluate(db, world, signal(db, world), "enforce").approved


def test_loss_on_one_account_is_measured_against_that_account(db, world):
    """A 4% loss on a small account is hidden in the combined figure but still stops it."""
    go_live(db)
    other_account(db, world, equity="1000000")
    db.execute(update(AccountSnapshot).where(AccountSnapshot.account_id == world["acc"].id)
               .values(equity=D("10430"), taken_at=world["fake"].now - timedelta(days=1)))
    d = evaluate(db, world, signal(db, world), "enforce")
    assert d.rejected_by == "daily_loss" and "account" in d.reason
    assert d.checks["daily_loss"]["portfolio"] < 0.1


def test_state_names_the_problem(db, world):
    other_account(db, world, age_s=900)
    live = {world["acc"].id: D("10012.5")}
    assert portfolio_state(db, world["fake"].now, live)["problems"] == [
        "account 777: last balance is 15 min old"]
