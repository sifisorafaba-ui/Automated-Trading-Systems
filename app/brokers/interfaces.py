"""(7) MT5 Integration Service — one adapter instance per terminal/account (RCG, Exness).

Each adapter runs in its own worker process because the MetaTrader5 Python package binds a
process to one terminal. Adapters translate MT5 structures into these DTOs; nothing outside
app/brokers imports MetaTrader5.
"""

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from app.domain import Direction, Timeframe


@dataclass(frozen=True)
class AccountSnapshot:
    login: int
    server: str
    company: str
    currency: str
    is_demo: bool
    balance: Decimal
    equity: Decimal
    margin: Decimal
    margin_free: Decimal
    margin_level: Decimal | None
    profit: Decimal
    leverage: int
    trade_allowed: bool
    terminal_build: int | None
    taken_at: datetime


@dataclass(frozen=True)
class SymbolSpec:
    symbol: str
    digits: int
    contract_size: Decimal
    tick_size: Decimal
    tick_value: Decimal
    volume_min: Decimal
    volume_max: Decimal
    volume_step: Decimal
    stops_level_points: int
    freeze_level_points: int
    profit_currency: str
    margin_currency: str
    trade_mode: int
    description: str = ""
    raw: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Quote:
    symbol: str
    bid: Decimal
    ask: Decimal
    time: datetime

    @property
    def spread(self) -> Decimal:
        return self.ask - self.bid


@dataclass(frozen=True)
class MarketTick:
    """Latest quote with its timing, for market monitoring (Phase 1 of the redesign).

    `time_utc` is the broker's tick time converted from server time to UTC; `received_at` is
    when this process read it (local UTC clock); `call_ms` is how long the terminal call took.
    """
    symbol: str
    bid: Decimal
    ask: Decimal
    time_utc: datetime
    received_at: datetime
    call_ms: float

    @property
    def spread(self) -> Decimal:
        return self.ask - self.bid

    @property
    def age_s(self) -> float:
        """Seconds between the broker's last tick and when it was read."""
        return (self.received_at - self.time_utc).total_seconds()


@dataclass(frozen=True)
class Bar:
    open_time: datetime  # UTC
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    tick_volume: int
    spread_points: int | None = None


@dataclass(frozen=True)
class OrderRequest:
    symbol: str
    direction: Direction
    volume: Decimal
    price: Decimal
    stop_loss: Decimal  # mandatory: adapters must reject a request without one
    take_profit: Decimal | None
    max_slippage_points: int
    magic_number: int
    comment: str  # carries signal_uid for reconciliation


@dataclass(frozen=True)
class BrokerResult:
    accepted: bool
    retcode: int
    comment: str
    order_ticket: int | None = None
    deal_ticket: int | None = None
    position_ticket: int | None = None
    fill_price: Decimal | None = None
    filled_volume: Decimal | None = None
    raw: dict = field(default_factory=dict)
    ambiguous: bool = False         # the order may exist: never send it again, look for it


@dataclass(frozen=True)
class OrderTrace:
    """What the broker's own records say about an order."""
    state: str                      # working | filled | refused | absent
    position_id: int | None = None  # for `filled`: the position it opened
    detail: str = ""


@dataclass(frozen=True)
class PositionSnapshot:
    ticket: int
    symbol: str
    direction: Direction
    volume: Decimal
    open_price: Decimal
    stop_loss: Decimal | None  # None/0 from broker = unprotected
    take_profit: Decimal | None
    profit: Decimal
    magic_number: int
    comment: str
    opened_at: datetime             # broker server time
    identifier: int | None = None   # opening order ticket (MT5 POSITION_IDENTIFIER)
    price_current: Decimal | None = None


@dataclass(frozen=True)
class ClosedDeal:
    ticket: int
    time: datetime      # broker server time
    entry: int          # 0 = in, 1 = out
    reason: int         # 4 = stop-loss, 5 = take-profit, 6 = stop-out, 3 = expert
    price: Decimal
    volume: Decimal
    profit: Decimal
    commission: Decimal
    swap: Decimal


class BrokerError(Exception):
    """Terminal unreachable, not logged in, or a call returned no data."""


class OrderPlacementDisabled(BrokerError):
    """Raised by every order-changing call until the execution engine exists (Phase 6)."""


class BrokerAdapter(Protocol):
    def connect(self) -> AccountSnapshot: ...
    def disconnect(self) -> None: ...
    def is_connected(self) -> bool: ...
    def account(self) -> AccountSnapshot: ...
    def all_symbols(self) -> list[SymbolSpec]: ...
    def symbol_spec(self, symbol: str) -> SymbolSpec: ...
    def quote(self, symbol: str) -> Quote: ...
    def latest_tick(self, symbol: str, server_offset_min: int,
                    dst_rule: str = "none") -> MarketTick: ...
    def forming_bar_open(self, symbol: str, timeframe: Timeframe, server_offset_min: int,
                         dst_rule: str = "none") -> datetime | None: ...
    def server_utc_offset_min(self, symbols: list[str]) -> int | None: ...
    def bars(self, symbol: str, timeframe: Timeframe, count: int,
             server_offset_min: int, dst_rule: str = "none") -> list[Bar]: ...
    def calc_profit(self, symbol: str, direction: Direction, volume: Decimal,
                    price_open: Decimal, price_close: Decimal) -> Decimal: ...
    def calc_margin(self, symbol: str, direction: Direction, volume: Decimal,
                    price: Decimal) -> Decimal: ...
    def check_order(self, request: OrderRequest) -> BrokerResult: ...
    def send_order(self, request: OrderRequest) -> BrokerResult: ...
    def modify_protection(self, position_ticket: int, stop_loss: Decimal,
                          take_profit: Decimal | None) -> BrokerResult: ...
    def close_position(self, position_ticket: int,
                       volume: Decimal | None = None) -> BrokerResult: ...
    def order_trace(self, order_ticket: int | None, comment: str, magic_number: int,
                    since: datetime) -> OrderTrace: ...
    def positions(self, magic_number: int | None = None) -> list[PositionSnapshot]: ...
    def history_deals(self, since: datetime, until: datetime) -> list[dict]: ...
