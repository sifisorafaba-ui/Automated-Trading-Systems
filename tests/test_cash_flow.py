"""Deposits and withdrawals are not trading P/L (daily-loss limit and dashboard)."""

from collections import namedtuple
from datetime import timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from app.domain import BrokerCode
from app.models import AccountSnapshot, TradingAccount
from app.risk.engine import account_state
from tests.test_worker import exness, make_worker

Deal = namedtuple("Deal", "ticket time type profit")


@pytest.mark.parametrize(
    "yesterday,flow",
    [
        (1012.5, 9000.0),  # topped up today
        (20012.5, -10000.0),
    ],
)  # withdrew today
def test_cash_flow_does_not_count_as_profit_or_loss(db, yesterday, flow):
    fake = exness()  # equity now 10,012.50
    server_now = int((fake.now + timedelta(minutes=fake.server_offset_min)).timestamp())
    fake.history_deals_get = lambda *a, **k: (
        Deal(1, server_now - 3600, 2, flow),  # DEAL_TYPE_BALANCE today
        Deal(2, server_now - 3500, 0, 55.0),  # a trade: not a cash flow
        Deal(3, server_now - 3 * 86400, 2, 1e6),
    )  # an old deposit: not today
    w = make_worker(BrokerCode.EXNESS, fake)
    w.tick()
    acc = db.scalar(select(TradingAccount))
    db.add(
        AccountSnapshot(
            account_id=acc.id,
            taken_at=fake.now - timedelta(days=1),
            balance=D(str(yesterday)),
            equity=D(str(yesterday)),
            margin=0,
            margin_free=D(str(yesterday)),
            profit=0,
        )
    )
    db.commit()
    latest = db.scalar(select(AccountSnapshot).order_by(AccountSnapshot.taken_at.desc()).limit(1))
    assert latest.cash_flow_today == D(str(flow))
    st = account_state(db, acc, fake.now)
    assert st["day_start_equity"] == D("10012.5")
    assert st["daily_loss_pct"] == 0


def test_unknown_cash_flow_falls_back_quietly(db):
    fake = exness()

    def broken(*a, **k):
        raise RuntimeError("history unavailable")

    fake.history_deals_get = broken
    w = make_worker(BrokerCode.EXNESS, fake)
    assert w.tick().value == "connected"
    latest = db.scalar(select(AccountSnapshot).order_by(AccountSnapshot.taken_at.desc()).limit(1))
    assert latest.cash_flow_today is None
