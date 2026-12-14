"""Position sizing with a gold-like contract: 100 units per lot, so 1 lot loses 100 per $1."""

from decimal import Decimal as D

import pytest

from app.domain import Direction
from app.risk.sizing import SizingRejected, size_position


def profit(direction: Direction, contract=100):
    sign = 1 if direction is Direction.BUY else -1
    return lambda v, o, c: sign * (c - o) * v * contract


def size(direction=Direction.BUY, entry="2650", stop="2640", equity="100000", **kw):
    args = dict(direction=direction, entry=D(entry), stop=D(stop), equity=D(equity),
                risk_pct=D("1.0"), volume_min=D("0.01"), volume_step=D("0.01"),
                volume_max=D("100"), calc_profit=profit(direction))
    return size_position(**(args | kw))


def test_one_percent_exactly():
    s = size()                                        # budget 1000, 1 lot loses 1000
    assert s.volume == D("1") and s.risk_amount == D("1000.00") and s.risk_pct == D("1.0000")


def test_slippage_and_commission_shrink_the_size():
    s = size(slippage_price=D("0.5"))                 # 10.5 x 100 = 1050 per lot
    assert s.volume == D("0.95") and s.risk_amount == D("997.50")
    s = size(commission_per_lot=D("7"))               # 1007 per lot
    assert s.volume == D("0.99") and s.risk_amount <= D("1000")


def test_rounds_down_never_up():
    s = size(equity="99999")                          # 0.99999 lots -> 0.99
    assert s.volume == D("0.99")
    s = size(volume_step=D("0.1"), volume_min=D("0.1"), equity="99999")   # RCG-style step
    assert s.volume == D("0.9")


def test_sell_mirrors_buy():
    s = size(Direction.SELL, entry="2640", stop="2650")
    assert s.volume == D("1") and s.risk_amount == D("1000.00")


def test_capped_at_broker_maximum():
    assert size(equity="100000000").volume == D("100")


@pytest.mark.parametrize("kw,msg", [
    ({"equity": "500"}, "minimum volume"),            # 0.01 lot risks 10 > budget 5
    ({"stop": "2660"}, "protective side"),
    ({"equity": "0"}, "equity"),
    ({"volume_step": D("0")}, "volume constraints"),
])
def test_rejections(kw, msg):
    with pytest.raises(SizingRejected, match=msg):
        size(**kw)


def test_risk_never_exceeds_budget_across_many_stops():
    for cents in range(37, 5000, 113):
        stop = D("2650") - D(cents) / 100
        s = size(stop=str(stop), equity="12345.67")
        assert s.risk_amount <= D("123.4567")
