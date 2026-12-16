"""A stand-in for the MetaTrader5 module, with the same function names, return shapes and
server-time behaviour. Tests flip its attributes to simulate failures."""

from collections import namedtuple
from datetime import UTC, datetime, timedelta

import numpy as np

SymbolInfo = namedtuple("SymbolInfo", [
    "name", "digits", "trade_contract_size", "trade_tick_size", "trade_tick_value",
    "volume_min", "volume_max", "volume_step", "trade_stops_level", "trade_freeze_level",
    "currency_profit", "currency_margin", "trade_mode", "description", "visible"])
AccountInfo = namedtuple("AccountInfo", [
    "login", "server", "company", "currency", "trade_mode", "balance", "equity", "margin",
    "margin_free", "margin_level", "profit", "leverage", "trade_allowed"])
TerminalInfo = namedtuple("TerminalInfo", ["connected", "trade_allowed", "build"])
Tick = namedtuple("Tick", ["time", "bid", "ask"])

RATE_DTYPE = [("time", "<i8"), ("open", "<f8"), ("high", "<f8"), ("low", "<f8"),
              ("close", "<f8"), ("tick_volume", "<u8"), ("spread", "<i4"),
              ("real_volume", "<u8")]


def sym(name, profit="USD", trade_mode=4, visible=False, digits=2, desc=""):
    return SymbolInfo(name, digits, 100.0, 0.01, 1.0, 0.01, 100.0, 0.01, 10, 0, profit,
                      profit, trade_mode, desc, visible)


class FakeMT5:
    TIMEFRAME_D1, TIMEFRAME_H4, TIMEFRAME_H1 = 16408, 16388, 16385
    TIMEFRAME_M15, TIMEFRAME_M5 = 15, 5
    ORDER_TYPE_BUY, ORDER_TYPE_SELL = 0, 1
    _TF_SECONDS = {16408: 86400, 16388: 14400, 16385: 3600, 15: 900, 5: 300}

    def __init__(self, company="Exness Technologies Ltd", login=12345678,
                 server="Exness-MT5Trial", currency="USD", demo=True,
                 symbols=None, server_offset_min=120,
                 now=datetime(2026, 12, 9, 14, 7, 30, tzinfo=UTC)):
        self.company, self.login, self.server, self.currency = company, login, server, currency
        self.demo = demo
        self.symbols = {s.name: s for s in (symbols if symbols is not None else [
            sym("XAUUSDm"), sym("US30m"), sym("USTECm"), sym("EURUSDm"), sym("BTCUSDm")])}
        self.server_offset_min = server_offset_min
        self.now = now                    # real UTC "now"
        self.tick_lag_s = 2               # how old the last tick is
        self.bid, self.ask = 2650.10, 2650.40
        self.algo_trading = True          # the terminal's Algo Trading button
        self.fail_initialize = False
        self.logged_in = True
        self.terminal_connected = True
        self.initialized = False
        self.calls: list[str] = []

    # --- connection
    def initialize(self, path=None, **kw):
        self.calls.append("initialize")
        if self.fail_initialize:
            return False
        self.initialized = True
        return True

    def shutdown(self):
        self.calls.append("shutdown")
        self.initialized = False

    def last_error(self):
        if self.fail_initialize:
            return (-10003, "IPC initialize failed")
        return (1, "Success") if self._check() else (-10004, "No IPC connection")

    def _check(self):
        return self.initialized and self.terminal_connected

    def terminal_info(self):
        if not self.initialized:
            return None
        return TerminalInfo(self.terminal_connected, self.algo_trading, 4755)

    def account_info(self):
        if not (self._check() and self.logged_in):
            return None
        return AccountInfo(self.login, self.server, self.company, self.currency,
                           0 if self.demo else 2, 10000.0, 10012.5, 0.0, 10012.5, 0.0, 12.5,
                           200, True)

    # --- symbols
    def symbols_get(self, group=None):
        return tuple(self.symbols.values()) if self._check() else None

    def symbol_info(self, name):
        return self.symbols.get(name) if self._check() else None

    def symbol_select(self, name, enable=True):
        if name not in self.symbols:
            return False
        self.symbols[name] = self.symbols[name]._replace(visible=enable)
        return True

    def _server_epoch(self) -> int:
        return int((self.now + timedelta(minutes=self.server_offset_min)).timestamp())

    def symbol_info_tick(self, name):
        if not self._check() or name not in self.symbols:
            return None
        return Tick(self._server_epoch() - self.tick_lag_s, self.bid, self.ask)

    # --- history: completed bars only from start_pos=1; times in server time
    def copy_rates_from_pos(self, symbol, timeframe, start_pos, count):
        if not self._check() or symbol not in self.symbols:
            return None
        step = self._TF_SECONDS[timeframe]
        forming_open = self._server_epoch() // step * step
        first = forming_open - (start_pos + count - 1) * step
        rows = []
        for i in range(count):
            t = first + i * step
            base = 2600.0 + (t // step % 50)
            rows.append((t, base, base + 5, base - 5, base + 1, 100, 20, 0))
        return np.array(rows, dtype=RATE_DTYPE)

    def positions_get(self, symbol=None, ticket=None, group=None):
        return () if self._check() else None

    def history_deals_get(self, *args, position=None, ticket=None, group=None):
        return ()

    def orders_get(self, symbol=None, ticket=None, group=None):
        return () if self._check() else None

    def history_orders_get(self, *args, position=None, ticket=None, group=None):
        return () if self._check() else None

    def order_calc_profit(self, action, symbol, volume, price_open, price_close):
        sign = 1 if action == self.ORDER_TYPE_BUY else -1
        return sign * (price_close - price_open) * volume * 100

    def order_calc_margin(self, action, symbol, volume, price):
        return volume * price * 100 / 200


# ---- a small simulated broker for execution tests ----------------------------------------
Position = namedtuple("Position", [
    "ticket", "identifier", "symbol", "type", "volume", "price_open", "sl", "tp", "profit",
    "magic", "comment", "time", "price_current"])
Deal = namedtuple("Deal", ["ticket", "position_id", "time", "entry", "reason", "price", "volume",
                           "profit", "commission", "swap", "order", "magic", "comment"],
                  defaults=[0, 0, ""])
Order = namedtuple("Order", ["ticket", "magic", "comment", "state", "position_id"])
TradeResult = namedtuple("TradeResult", [
    "retcode", "deal", "order", "volume", "price", "bid", "ask", "comment", "request_id",
    "retcode_external", "request"])
CheckResult = namedtuple("CheckResult", [
    "retcode", "balance", "equity", "profit", "margin", "margin_free", "margin_level",
    "comment", "request"])


class FakeBroker(FakeMT5):
    """FakeMT5 plus orders, positions and deal history. Knobs simulate broker failures."""

    CONTRACT = 100.0

    def __init__(self, **kw):
        super().__init__(**kw)
        self.open_positions: dict[int, Position] = {}
        self.deals: list[Deal] = []
        self.sent: list[dict] = []
        self._next = 70000
        # failure knobs
        self.check_retcode = 0
        self.send_retcode = 10009
        self.drop_sl = False             # broker opens the position without our stop
        self.reject_modify = False
        self.close_fails = False
        self.hide_positions = 0          # positions_get returns nothing this many times
        self.fill_slippage = 0.0
        self.silent_fills = False        # the order is executed but the answer is a timeout
        self.crash_on_send = None        # exception raised by order_send ...
        self.crash_after_fill = False    # ... after the broker executed the order
        self.working: list[Order] = []   # accepted, not executed yet
        self.order_history: list[Order] = []
        self.positions_fail = False      # positions_get returns None (the call failed)

    def _id(self):
        self._next += 1
        return self._next

    def _ts(self):
        return self._server_epoch()      # MT5 reports broker server time

    def _pnl(self, p, exit_price):
        sign = 1 if p.type == self.ORDER_TYPE_BUY else -1
        return round(sign * (exit_price - p.price_open) * p.volume * self.CONTRACT, 2)

    def order_check(self, req):
        self.calls.append("order_check")
        return CheckResult(self.check_retcode, 0, 0, 0, 0, 0, 0,
                           "Done" if self.check_retcode == 0 else "check failed", req)

    def order_send(self, req):
        self.calls.append("order_send")
        self.sent.append(dict(req))
        if req["action"] == 6:                                     # SL/TP modify
            p = self.open_positions.get(req["position"])
            wrong_side = p is not None and (req["sl"] >= self.bid if p.type == self.ORDER_TYPE_BUY
                                            else req["sl"] <= self.ask)
            if p is None or self.reject_modify or wrong_side:
                return TradeResult(10016, 0, 0, 0, 0, 0, 0, "Invalid stops", 0, 0, req)
            self.open_positions[p.ticket] = p._replace(sl=req["sl"], tp=req.get("tp", 0.0))
            return TradeResult(10009, 0, 0, 0, 0, 0, 0, "Request executed", 0, 0, req)
        if "position" in req:                                      # close
            p = self.open_positions.get(req["position"])
            if p is None or self.close_fails:
                return TradeResult(10013, 0, 0, 0, 0, 0, 0, "Invalid request", 0, 0, req)
            self.close(p.ticket, req["price"], reason=3)
            return TradeResult(10009, self._id(), self._id(), req["volume"], req["price"],
                               self.bid, self.ask, "Request executed", 0, 0, req)
        if self.crash_on_send and not self.crash_after_fill:
            raise self.crash_on_send
        if self.send_retcode != 10009:
            return TradeResult(self.send_retcode, 0, 0, 0, 0, 0, 0, "rejected", 0, 0, req)
        order = self._id()
        price = req["price"] + (self.fill_slippage if req["type"] == 0 else -self.fill_slippage)
        p = Position(order, order, req["symbol"], req["type"], req["volume"], price,
                     0.0 if self.drop_sl else req["sl"], req.get("tp", 0.0), 0.0,
                     req["magic"], req["comment"], self._ts(),
                     self.bid if req["type"] == 0 else self.ask)
        self.open_positions[order] = p
        self.deals.append(Deal(self._id(), order, self._ts(), 0, 3, price, req["volume"],
                               0.0, -0.5, 0.0, order, req["magic"], req["comment"]))
        self.order_history.append(Order(order, req["magic"], req["comment"], 4, order))
        if self.crash_on_send:
            raise self.crash_on_send
        if self.silent_fills:
            return TradeResult(10012, 0, 0, 0, 0, 0, 0, "Request canceled by timeout", 0, 0, req)
        return TradeResult(10009, self._id(), order, req["volume"], price, self.bid,
                           self.ask, "Request executed", 0, 0, req)

    def close(self, ticket, price, reason=4):
        """Broker-side close (reason 4 = stop-loss, 5 = take-profit, 3 = expert)."""
        p = self.open_positions.pop(ticket)
        self.deals.append(Deal(self._id(), ticket, self._ts(), 1, reason, price, p.volume,
                               self._pnl(p, price), -0.5, 0.0))

    def positions_get(self, symbol=None, ticket=None, group=None):
        if not self._check() or self.positions_fail:
            return None
        if self.hide_positions > 0:
            self.hide_positions -= 1
            return ()
        out = []
        for p in self.open_positions.values():
            cur = self.bid if p.type == self.ORDER_TYPE_BUY else self.ask
            p = p._replace(price_current=cur, profit=self._pnl(p, cur))
            if (symbol is None or p.symbol == symbol) and (ticket is None or p.ticket == ticket):
                out.append(p)
        return tuple(out)

    def history_deals_get(self, *args, position=None, ticket=None, group=None):
        return tuple(d for d in self.deals if position is None or d.position_id == position)

    def orders_get(self, symbol=None, ticket=None, group=None):
        return tuple(self.working) if self._check() else None

    def history_orders_get(self, *args, position=None, ticket=None, group=None):
        return tuple(self.order_history) if self._check() else None
