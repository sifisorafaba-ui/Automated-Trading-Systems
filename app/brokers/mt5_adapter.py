"""MetaTrader 5 adapter.

One instance per process: the MetaTrader5 package holds a single global terminal connection,
which is why each broker runs in its own worker process.

Orders (Phase 6): every order-changing call first re-reads the logged-in account and refuses
unless it is a DEMO account (or `allow_live_orders` was set, which only the worker does when
LIVE_TRADING_ALLOWED is true). Market orders always carry the stop-loss in the request.

The `mt5` module is injected so tests can use a fake. Nothing outside app/brokers imports
MetaTrader5.

Times: MT5 returns bar and tick times as epoch seconds in the broker's *server* timezone. They
are converted to real UTC using the server offset measured from a live tick.
"""

import contextlib
import os
import time as _time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import psutil

from app.brokers.interfaces import (
    AccountSnapshot,
    Bar,
    BrokerError,
    BrokerResult,
    ClosedDeal,
    MarketTick,
    OrderPlacementDisabled,
    OrderRequest,
    OrderTrace,
    PositionSnapshot,
    Quote,
    SymbolSpec,
)
from app.domain import Direction, Timeframe
from app.market_data.servertime import server_to_utc

ACCOUNT_TRADE_MODE_DEMO = 0
# MT5 Python bridge errors meaning the terminal process can't be reached (send, receive,
# init, connect, timeout) - as opposed to a running terminal with no account logged in.
_IPC_ERRORS = {-10001, -10002, -10003, -10004, -10005}

TRADE_ACTION_DEAL, TRADE_ACTION_SLTP = 1, 6
ORDER_TIME_GTC = 0
ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN = 0, 1, 2
SYMBOL_FILLING_FOK, SYMBOL_FILLING_IOC = 1, 2        # bits of symbol_info().filling_mode
RETCODE_OK = {10008, 10009, 10010}                    # placed, done, done partially
# Answers that mean the order was refused and does not exist. Anything else that is not a
# success (timeout, processing error, no connection, an unknown code, no answer at all) is
# ambiguous: the order may exist, so it is looked up and never sent again.
RETCODE_REFUSED = {10004, 10006, 10007, *range(10013, 10028), 10029, 10030, *range(10032, 10047)}
ORDER_STATES_REFUSED = {2, 5, 6}                      # canceled, rejected, expired
ORDER_STATES_FILLED = {3, 4}                          # partial, filled
COMMENT_MAX = 31                                      # MT5 truncates longer comments
# DEAL_TYPE_BALANCE, CREDIT, CORRECTION, BONUS: money in/out that is not trading P/L.
CASH_FLOW_TYPES = {2, 3, 5, 6}

# Offsets outside this range are not real timezones; reject them.
_MIN_OFFSET_MIN, _MAX_OFFSET_MIN = -12 * 60, 14 * 60
# A tick older than this cannot be used to measure the offset (market closed / quiet).
_MAX_TICK_LAG_S = 90


class TerminalNotRunning(BrokerError):
    """The configured terminal isn't open and auto-launch is off."""


def terminal_running(path: str) -> bool:
    """Is a process running from exactly this terminal64.exe? (Not just any MT5 terminal.)"""
    target = os.path.normcase(os.path.abspath(path))
    name = os.path.basename(target)
    for proc in psutil.process_iter(["name", "exe"]):
        if (proc.info["name"] or "").lower() != name:
            continue
        exe = proc.info["exe"]          # None when Windows denies access; then not a match
        if exe and os.path.normcase(os.path.abspath(exe)) == target:
            return True
    return False


def _d(value: Any) -> Decimal:
    # MT5 returns floats; 3694.407 can arrive as 3694.4069999999997. Prices, volumes and
    # money never need more than 8 decimals, so round away the binary noise.
    if isinstance(value, float):
        value = round(value, 8)
    return Decimal(str(value))


class MT5Adapter:
    def __init__(self, mt5: Any, terminal_path: str, timeout_ms: int = 60_000,
                 clock=_time.time, allow_live_orders: bool = False,
                 auto_launch: bool = False):
        self.mt5 = mt5
        self.terminal_path = terminal_path
        self.allow_live_orders = allow_live_orders
        # MetaTrader5.initialize(path) STARTS the terminal if it isn't running. With
        # auto_launch off we only ever attach to a terminal the operator has opened.
        self.auto_launch = auto_launch
        self.timeout_ms = timeout_ms
        self._clock = clock
        self._tf = {
            Timeframe.D1: mt5.TIMEFRAME_D1,
            Timeframe.H4: mt5.TIMEFRAME_H4,
            Timeframe.H1: mt5.TIMEFRAME_H1,
            Timeframe.M15: mt5.TIMEFRAME_M15,
            Timeframe.M5: mt5.TIMEFRAME_M5,
        }

    # ---- connection -------------------------------------------------------------------
    def connect(self) -> AccountSnapshot:
        # Credentials are never passed: the terminal must already be logged in.
        if not self.auto_launch and not terminal_running(self.terminal_path):
            raise TerminalNotRunning(
                f"MT5 terminal is not open ({self.terminal_path}); open it - automatic launch "
                f"is off (MT5_AUTO_LAUNCH=false)")
        if not self.mt5.initialize(self.terminal_path, timeout=self.timeout_ms):
            raise BrokerError(f"MT5 initialize failed: {self.mt5.last_error()}")
        return self.account()

    def disconnect(self) -> None:
        with contextlib.suppress(Exception):  # shutting down a dead terminal must not raise
            self.mt5.shutdown()

    def is_connected(self) -> bool:
        info = self.mt5.terminal_info()
        return bool(info and info.connected)

    def account(self) -> AccountSnapshot:
        acc = self.mt5.account_info()
        if acc is None:
            err = self.mt5.last_error()
            if err and err[0] in _IPC_ERRORS:
                raise BrokerError(f"lost contact with the MT5 terminal (closed or restarting?): "
                                  f"{err}")
            raise BrokerError(f"terminal is not logged in to an account: {err}")
        term = self.mt5.terminal_info()
        if term is None or not term.connected:
            raise BrokerError("terminal has no connection to the broker's trade server")
        return AccountSnapshot(
            login=acc.login,
            server=acc.server,
            company=acc.company,
            currency=acc.currency,
            is_demo=acc.trade_mode == ACCOUNT_TRADE_MODE_DEMO,
            balance=_d(acc.balance),
            equity=_d(acc.equity),
            margin=_d(acc.margin),
            margin_free=_d(acc.margin_free),
            margin_level=_d(acc.margin_level) if acc.margin_level else None,
            profit=_d(acc.profit),
            leverage=acc.leverage,
            trade_allowed=bool(acc.trade_allowed and term.trade_allowed),
            terminal_build=getattr(term, "build", None),
            taken_at=datetime.now(UTC),
        )

    # ---- symbols ----------------------------------------------------------------------
    @staticmethod
    def _spec(info: Any) -> SymbolSpec:
        return SymbolSpec(
            symbol=info.name,
            digits=info.digits,
            contract_size=_d(info.trade_contract_size),
            tick_size=_d(info.trade_tick_size),
            tick_value=_d(info.trade_tick_value),
            volume_min=_d(info.volume_min),
            volume_max=_d(info.volume_max),
            volume_step=_d(info.volume_step),
            stops_level_points=info.trade_stops_level,
            freeze_level_points=info.trade_freeze_level,
            profit_currency=info.currency_profit,
            margin_currency=info.currency_margin,
            trade_mode=info.trade_mode,
            description=info.description or "",
            raw=dict(info._asdict()),
        )

    def all_symbols(self) -> list[SymbolSpec]:
        infos = self.mt5.symbols_get()
        if infos is None:
            raise BrokerError(f"symbols_get failed: {self.mt5.last_error()}")
        return [self._spec(i) for i in infos]

    def symbol_spec(self, symbol: str) -> SymbolSpec:
        info = self.mt5.symbol_info(symbol)
        if info is None:
            raise BrokerError(f"symbol {symbol!r} not found on this account")
        if not info.visible:
            # Must be in Market Watch for ticks/history to be available.
            if not self.mt5.symbol_select(symbol, True):
                raise BrokerError(f"cannot add {symbol!r} to Market Watch")
            info = self.mt5.symbol_info(symbol)
        return self._spec(info)

    def latest_tick(self, symbol: str, server_offset_min: int,
                    dst_rule: str = "none") -> MarketTick:
        """The latest tick with its time in UTC (millisecond precision where the terminal
        provides it) and the duration of the terminal call. Raises BrokerError when there is
        no tick or the quote is invalid; staleness is the caller's decision (see age_s)."""
        t0 = _time.perf_counter()
        tick = self.mt5.symbol_info_tick(symbol)
        call_ms = (_time.perf_counter() - t0) * 1000
        received = datetime.fromtimestamp(self._clock(), UTC)
        if tick is None:
            raise BrokerError(f"no tick for {symbol!r}: {self.mt5.last_error()}")
        bid, ask = _d(tick.bid), _d(tick.ask)
        if bid <= 0 or ask <= 0 or ask < bid:
            raise BrokerError(f"invalid quote for {symbol!r}: bid {bid} ask {ask}")
        msc = getattr(tick, "time_msc", 0) or 0
        server_dt = datetime.fromtimestamp(msc / 1000 if msc else tick.time, UTC)
        return MarketTick(symbol=symbol, bid=bid, ask=ask,
                          time_utc=server_to_utc(server_dt, server_offset_min, dst_rule),
                          received_at=received, call_ms=round(call_ms, 3))

    def forming_bar_open(self, symbol: str, timeframe: Timeframe, server_offset_min: int,
                         dst_rule: str = "none") -> datetime | None:
        """Open time (UTC) of the bar still forming, or None if the terminal has none."""
        rates = self.mt5.copy_rates_from_pos(symbol, self._tf[timeframe], 0, 1)
        if rates is None or len(rates) == 0:
            return None
        return server_to_utc(datetime.fromtimestamp(int(rates[-1]["time"]), UTC),
                             server_offset_min, dst_rule)

    def quote(self, symbol: str) -> Quote:
        tick = self.mt5.symbol_info_tick(symbol)
        if tick is None:
            raise BrokerError(f"no tick for {symbol!r}: {self.mt5.last_error()}")
        return Quote(symbol=symbol, bid=_d(tick.bid), ask=_d(tick.ask),
                     time=datetime.fromtimestamp(tick.time, UTC))  # server time, not UTC

    # ---- time -------------------------------------------------------------------------
    def server_utc_offset_min(self, symbols: list[str]) -> int | None:
        """Server time minus UTC, rounded to 30 minutes, measured from the freshest tick.

        Returns None when no tick is recent enough (market closed, weekend): callers keep the
        last known offset rather than guess.
        """
        now = self._clock()
        best: tuple[float, int] | None = None
        for symbol in symbols:
            tick = self.mt5.symbol_info_tick(symbol)
            if tick is None:
                continue
            diff_s = tick.time - now
            offset_min = round(diff_s / 1800) * 30
            residue = abs(diff_s - offset_min * 60)
            if residue > _MAX_TICK_LAG_S or not _MIN_OFFSET_MIN <= offset_min <= _MAX_OFFSET_MIN:
                continue
            if best is None or residue < best[0]:
                best = (residue, offset_min)
        return best[1] if best else None

    # ---- history ----------------------------------------------------------------------
    def bars(self, symbol: str, timeframe: Timeframe, count: int,
             server_offset_min: int, dst_rule: str = "none") -> list[Bar]:
        """The last `count` COMPLETED bars (position 0, the forming bar, is skipped), in UTC.
        `server_offset_min` is the broker's standard offset; `dst_rule` adds the summer hour."""
        rates = self.mt5.copy_rates_from_pos(symbol, self._tf[timeframe], 1, count)
        if rates is None:
            raise BrokerError(f"copy_rates_from_pos({symbol}, {timeframe}) failed: "
                              f"{self.mt5.last_error()}")
        out = []
        for r in rates:
            server_dt = datetime.fromtimestamp(int(r["time"]), UTC)
            out.append(Bar(
                open_time=server_to_utc(server_dt, server_offset_min, dst_rule),
                open=_d(r["open"]),
                high=_d(r["high"]),
                low=_d(r["low"]),
                close=_d(r["close"]),
                tick_volume=int(r["tick_volume"]),
                spread_points=int(r["spread"]),
            ))
        return out

    def bars_range(self, symbol: str, timeframe: Timeframe, start_server: datetime,
                   end_server: datetime, server_offset_min: int,
                   dst_rule: str = "none") -> list[Bar]:
        """Bars opening between two broker-server times (for history backfill), in UTC.
        Times are passed tz-aware so the library doesn't apply the PC's local time zone."""
        rates = self.mt5.copy_rates_range(symbol, self._tf[timeframe],
                                          start_server.replace(tzinfo=UTC),
                                          end_server.replace(tzinfo=UTC))
        if rates is None:
            raise BrokerError(f"copy_rates_range({symbol}, {timeframe}) failed: "
                              f"{self.mt5.last_error()}")
        return [Bar(open_time=server_to_utc(datetime.fromtimestamp(int(r["time"]), UTC),
                                            server_offset_min, dst_rule),
                    open=_d(r["open"]), high=_d(r["high"]), low=_d(r["low"]),
                    close=_d(r["close"]), tick_volume=int(r["tick_volume"]),
                    spread_points=int(r["spread"])) for r in rates]

    # ---- read-only calculators (used by the risk engine later) ------------------------
    def _order_type(self, direction: Direction) -> int:
        return self.mt5.ORDER_TYPE_BUY if direction is Direction.BUY else self.mt5.ORDER_TYPE_SELL

    def calc_profit(self, symbol: str, direction: Direction, volume: Decimal,
                    price_open: Decimal, price_close: Decimal) -> Decimal:
        v = self.mt5.order_calc_profit(self._order_type(direction), symbol, float(volume),
                                       float(price_open), float(price_close))
        if v is None:
            raise BrokerError(f"order_calc_profit failed: {self.mt5.last_error()}")
        return _d(v)

    def calc_margin(self, symbol: str, direction: Direction, volume: Decimal,
                    price: Decimal) -> Decimal:
        v = self.mt5.order_calc_margin(self._order_type(direction), symbol, float(volume),
                                       float(price))
        if v is None:
            raise BrokerError(f"order_calc_margin failed: {self.mt5.last_error()}")
        return _d(v)

    def _position(self, p) -> PositionSnapshot:
        return PositionSnapshot(
            ticket=p.ticket, symbol=p.symbol,
            direction=Direction.BUY if p.type == self.mt5.ORDER_TYPE_BUY else Direction.SELL,
            volume=_d(p.volume), open_price=_d(p.price_open),
            stop_loss=_d(p.sl) if p.sl else None, take_profit=_d(p.tp) if p.tp else None,
            profit=_d(p.profit), magic_number=p.magic, comment=p.comment,
            opened_at=datetime.fromtimestamp(p.time, UTC),
            identifier=getattr(p, "identifier", None),
            price_current=_d(p.price_current) if getattr(p, "price_current", None) else None)

    def positions(self, magic_number: int | None = None) -> list[PositionSnapshot]:
        raw = self.mt5.positions_get()
        if raw is None:
            raise BrokerError(f"positions_get failed: {self.mt5.last_error()}")
        return [self._position(p) for p in raw
                if magic_number is None or p.magic == magic_number]

    def position(self, ticket: int) -> PositionSnapshot | None:
        raw = self._rows(self.mt5.positions_get(ticket=ticket), "positions_get")
        return self._position(raw[0]) if raw else None

    def _rows(self, raw, what: str):
        """None can mean "nothing matches" or "the call failed". Only the first is an empty
        list: a failed call must never be read as "the position is gone"."""
        if raw is not None:
            return raw
        err = self.mt5.last_error()
        if err and err[0] == 1:
            return ()
        raise BrokerError(f"{what} failed: {err}")

    def order_trace(self, order_ticket: int | None, comment: str, magic_number: int,
                    since: datetime) -> OrderTrace:
        """Look for an order in the broker's own records: working orders, then deals, then
        order history. `since` is UTC; the window is widened for any server time zone."""
        def ours(o, ticket_attr="ticket") -> bool:
            if order_ticket and getattr(o, ticket_attr, None) == order_ticket:
                return True
            return o.magic == magic_number and o.comment == comment

        for o in self._rows(self.mt5.orders_get(), "orders_get"):
            if ours(o):
                return OrderTrace("working", detail=f"order {o.ticket} still working")
        lo, hi = since - timedelta(days=1), since + timedelta(days=30)
        for d in self._rows(self.mt5.history_deals_get(lo, hi), "history_deals_get"):
            if d.entry == 0 and ours(d, "order"):
                return OrderTrace("filled", d.position_id, f"deal {d.ticket}")
        for o in self._rows(self.mt5.history_orders_get(lo, hi), "history_orders_get"):
            if ours(o):
                if o.state in ORDER_STATES_REFUSED:
                    return OrderTrace("refused", detail=f"order {o.ticket} state {o.state}")
                if o.state in ORDER_STATES_FILLED:
                    return OrderTrace("filled", o.position_id, f"order {o.ticket}")
                return OrderTrace("working", detail=f"order {o.ticket} state {o.state}")
        return OrderTrace("absent")

    def find_position(self, symbol: str, order_ticket: int | None,
                      comment: str | None) -> PositionSnapshot | None:
        """The position an order opened: by identifier/ticket, else by our comment."""
        raw = self._rows(self.mt5.positions_get(symbol=symbol), "positions_get")
        for p in raw:
            if order_ticket and order_ticket in (p.ticket, getattr(p, "identifier", None)):
                return self._position(p)
        for p in raw:
            if comment and p.comment == comment:
                return self._position(p)
        return None

    def position_deals(self, position_ticket: int) -> list[ClosedDeal]:
        raw = self.mt5.history_deals_get(position=position_ticket)
        if raw is None:
            raise BrokerError(f"history_deals_get failed: {self.mt5.last_error()}")
        return [ClosedDeal(ticket=d.ticket, time=datetime.fromtimestamp(d.time, UTC),
                           entry=d.entry, reason=d.reason, price=_d(d.price),
                           volume=_d(d.volume), profit=_d(d.profit),
                           commission=_d(d.commission), swap=_d(d.swap)) for d in raw]

    def cash_flows(self, since_server: datetime,
                   until_server: datetime) -> list[tuple[int, Decimal]]:
        """(server epoch, amount) of non-trading balance deals: deposits/withdrawals,
        credits, corrections, bonuses. Arguments and times are broker server time."""
        raw = self.mt5.history_deals_get(since_server, until_server)
        if raw is None:
            raise BrokerError(f"history_deals_get failed: {self.mt5.last_error()}")
        return [(d.time, _d(d.profit)) for d in raw if getattr(d, "type", None) in CASH_FLOW_TYPES]

    # ---- order placement --------------------------------------------------------------
    def _guard(self) -> None:
        acc = self.mt5.account_info()
        if acc is None:
            raise BrokerError(f"no account for order: {self.mt5.last_error()}")
        if acc.trade_mode != ACCOUNT_TRADE_MODE_DEMO and not self.allow_live_orders:
            raise OrderPlacementDisabled(
                f"account {acc.login} is not a demo account; live orders are not allowed")

    def _filling(self, symbol: str) -> int:
        info = self.mt5.symbol_info(symbol)
        mode = getattr(info, "filling_mode", 0) if info else 0
        if mode & SYMBOL_FILLING_FOK:
            return ORDER_FILLING_FOK
        if mode & SYMBOL_FILLING_IOC:
            return ORDER_FILLING_IOC
        return ORDER_FILLING_RETURN

    def _result(self, res, request: dict) -> BrokerResult:
        if res is None:
            code, msg = self.mt5.last_error()
            return BrokerResult(False, code, f"no response: {msg}", raw={"request": request},
                                ambiguous=True)
        raw = {"request": request, "result": {k: v for k, v in res._asdict().items()
                                              if k != "request"}}
        return BrokerResult(
            accepted=res.retcode in RETCODE_OK, retcode=res.retcode, comment=res.comment,
            order_ticket=res.order or None, deal_ticket=res.deal or None,
            fill_price=_d(res.price) if res.price else None,
            filled_volume=_d(res.volume) if res.volume else None, raw=raw,
            ambiguous=res.retcode not in RETCODE_OK and res.retcode not in RETCODE_REFUSED)

    def _deal_request(self, r: OrderRequest) -> dict:
        if r.stop_loss is None or r.stop_loss <= 0:
            raise OrderPlacementDisabled("refusing an order without a stop-loss")
        req = {"action": TRADE_ACTION_DEAL, "symbol": r.symbol, "volume": float(r.volume),
               "type": self._order_type(r.direction), "price": float(r.price),
               "sl": float(r.stop_loss), "deviation": int(r.max_slippage_points),
               "magic": int(r.magic_number), "comment": r.comment[:COMMENT_MAX],
               "type_time": ORDER_TIME_GTC, "type_filling": self._filling(r.symbol)}
        if r.take_profit is not None:
            req["tp"] = float(r.take_profit)
        return req

    def check_order(self, request: OrderRequest) -> BrokerResult:
        """The broker's pre-check (margin, stops distance, volume). retcode 0 = OK."""
        self._guard()
        req = self._deal_request(request)
        res = self.mt5.order_check(req)
        if res is None:
            return self._result(None, req)
        # MqlTradeCheckResult: retcode, balance, equity, profit, margin, margin_free,
        # margin_level, comment - no order/deal/price fields, unlike order_send's result.
        raw = {"request": req, "result": {k: v for k, v in res._asdict().items()
                                          if k != "request"}}
        return BrokerResult(res.retcode == 0, res.retcode, res.comment, raw=raw)

    def send_order(self, request: OrderRequest) -> BrokerResult:
        self._guard()
        req = self._deal_request(request)
        return self._result(self.mt5.order_send(req), req)

    def modify_protection(self, position_ticket: int, stop_loss: Decimal,
                          take_profit: Decimal | None) -> BrokerResult:
        self._guard()
        if stop_loss is None or stop_loss <= 0:
            raise OrderPlacementDisabled("refusing to remove a stop-loss")
        pos = self._rows(self.mt5.positions_get(ticket=position_ticket), "positions_get")
        if not pos:
            return BrokerResult(False, -1, "position not found")
        req = {"action": TRADE_ACTION_SLTP, "position": position_ticket,
               "symbol": pos[0].symbol, "sl": float(stop_loss),
               "tp": float(take_profit) if take_profit is not None else 0.0}
        return self._result(self.mt5.order_send(req), req)

    def close_position(self, position_ticket: int, volume: Decimal | None = None,
                       max_slippage_points: int = 100, magic_number: int = 0,
                       comment: str = "close") -> BrokerResult:
        self._guard()
        pos = self._rows(self.mt5.positions_get(ticket=position_ticket), "positions_get")
        if not pos:
            return BrokerResult(False, -1, "position not found")
        p = pos[0]
        tick = self.mt5.symbol_info_tick(p.symbol)
        if tick is None:
            raise BrokerError(f"no price to close {p.symbol!r}: {self.mt5.last_error()}")
        buy_pos = p.type == self.mt5.ORDER_TYPE_BUY
        req = {"action": TRADE_ACTION_DEAL, "symbol": p.symbol, "position": position_ticket,
               "volume": float(volume if volume is not None else p.volume),
               "type": self.mt5.ORDER_TYPE_SELL if buy_pos else self.mt5.ORDER_TYPE_BUY,
               "price": tick.bid if buy_pos else tick.ask, "deviation": max_slippage_points,
               "magic": magic_number or p.magic, "comment": comment[:COMMENT_MAX],
               "type_time": ORDER_TIME_GTC, "type_filling": self._filling(p.symbol)}
        return self._result(self.mt5.order_send(req), req)
