"""Position sizing.

volume = risk budget / loss per lot, rounded DOWN to the broker's volume step.

* risk budget = equity x risk % (account currency).
* loss per lot = the broker's own profit calculation for 1 lot from entry to the stop, moved
  further by the slippage allowance, plus round-trip commission per lot. Using the broker's
  calculation means contract size, tick value and currency conversion are always the broker's,
  never a generic pip-value formula.
* The final volume is re-priced with the broker calculation; if rounding left it over budget
  it is stepped down once more.
* Rejected if even the broker's minimum volume would risk more than the budget.
"""

from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal

from app.domain import Direction


class SizingRejected(ValueError):
    pass


@dataclass(frozen=True)
class Sizing:
    volume: Decimal
    risk_amount: Decimal        # account currency, at the stop incl. slippage + commission
    risk_pct: Decimal           # of equity
    budget: Decimal
    loss_per_lot: Decimal
    effective_stop: Decimal     # stop moved by the slippage allowance


def size_position(*, direction: Direction, entry: Decimal, stop: Decimal, equity: Decimal,
                  risk_pct: Decimal, volume_min: Decimal, volume_step: Decimal,
                  volume_max: Decimal, slippage_price: Decimal = Decimal(0),
                  commission_per_lot: Decimal = Decimal(0),
                  calc_profit: Callable[[Decimal, Decimal, Decimal], Decimal]) -> Sizing:
    """`calc_profit(volume, price_open, price_close)` = broker profit (negative = loss)."""
    if equity <= 0:
        raise SizingRejected("equity is not positive")
    if (direction is Direction.BUY and stop >= entry) or (
            direction is Direction.SELL and stop <= entry):
        raise SizingRejected("stop is not on the protective side of the entry")
    if volume_step <= 0 or volume_min <= 0:
        raise SizingRejected("broker volume constraints missing")

    effective_stop = stop - slippage_price if direction is Direction.BUY else stop + slippage_price
    budget = equity * risk_pct / Decimal(100)

    def loss(volume: Decimal) -> Decimal:
        return -calc_profit(volume, entry, effective_stop) + commission_per_lot * volume

    per_lot = loss(Decimal(1))
    if per_lot <= 0:
        raise SizingRejected("broker reports no loss at the stop; contract data suspect")

    steps = (budget / per_lot / volume_step).to_integral_value(rounding=ROUND_DOWN)
    volume = min(steps * volume_step, volume_max)
    volume = (volume / volume_step).to_integral_value(rounding=ROUND_DOWN) * volume_step
    if volume >= volume_min and loss(volume) > budget:
        volume -= volume_step
    if volume < volume_min:
        raise SizingRejected(
            f"minimum volume {volume_min} would risk {loss(volume_min):.2f}, "
            f"over the {budget:.2f} budget")
    risk = loss(volume)
    return Sizing(volume=volume.normalize(), risk_amount=risk.quantize(Decimal("0.01")),
                  risk_pct=(risk / equity * 100).quantize(Decimal("0.0001")), budget=budget,
                  loss_per_lot=per_lot, effective_stop=effective_stop)
