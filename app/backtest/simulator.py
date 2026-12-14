"""Stage B: simulate one account trading the Stage A signals, bar by bar on M5 data.

Fill model (deliberately conservative):
* Entry at the OPEN of the bar after the signal bar (the signal is only known at its close).
  BUY pays ask = bid + the bar's spread; both sides pay `entry_slip_spreads` x spread slippage.
  If that bar is missing (market closed) the signal expires, as it does live after 10 min.
* The live R:R and stop/target sides are re-checked at the fill price (as the risk engine does).
* Exits: a BUY's stop and target trigger on the bid, a SELL's on the ask (bid + spread).
  A bar that opens beyond the stop fills at its open (a gap), not at the stop. A bar that
  touches both stop and target counts as a STOP. Stops pay `stop_slip_spreads` x spread.
* Money per price unit per lot = tick_value / tick_size from the broker's contract snapshot
  (account currency at today's exchange rate: an approximation for older trades).
* Commission per lot round trip; swap per night from the symbol's MT5 swap settings, triple on
  its rollover3days weekday, nothing on weekend rollovers.
* Risk rules as live: risk %, max open trades, one per instrument, combined and correlated open
  risk, consecutive-loss lockout and daily loss limit (both until the next UTC day).
* Trade management (break-even, ATR trailing) is applied at bar close, effective next bar.
"""

import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import pandas as pd

from app.backtest.signals import SignalRecord
from app.market_data.servertime import offset_at

CORRELATION = {"US30": "us_indices", "NAS100": "us_indices", "XAUUSD": "gold"}
STEP = timedelta(minutes=5)


@dataclass(frozen=True)
class SymbolSpec:
    symbol: str
    instrument: str
    digits: int
    tick_size: float
    tick_value: float
    contract_size: float
    volume_min: float
    volume_step: float
    volume_max: float
    swap_mode: int = 0
    swap_long: float = 0.0
    swap_short: float = 0.0
    rollover3: int = 2           # weekday (Mon=0) whose rollover is charged x3; MT5 default Wed

    @property
    def point(self) -> float:
        return 10.0 ** -self.digits

    @property
    def money_per_unit(self) -> float:        # account currency per 1.0 price move per lot
        return self.tick_value / self.tick_size


@dataclass(frozen=True)
class Costs:
    commission_per_lot: float = 0.0           # round trip, account currency
    entry_slip_spreads: float = 0.5
    stop_slip_spreads: float = 1.0
    include_swap: bool = True


@dataclass(frozen=True)
class RiskRules:
    risk_pct: float = 1.0
    max_open: int = 4
    max_per_instrument: int = 1
    max_consecutive_losses: int = 3
    max_daily_loss_pct: float = 3.0
    max_open_risk_pct: float = 2.0
    max_correlated_pct: float = 1.5
    min_rr: float = 2.0


@dataclass(frozen=True)
class Management:
    break_even: bool = False
    be_trigger_r: float = 1.0
    be_offset_points: float = 0.0
    trailing: bool = False
    trail_atr_mult: float = 1.5


@dataclass
class Position:
    sig: SignalRecord
    spec: SymbolSpec
    buy: bool
    volume: float
    entry_time: datetime
    entry: float
    stop: float
    initial_stop: float
    target: float | None
    risk_money: float
    swap: float = 0.0
    be_done: bool = False
    last_server_day: object = None


@dataclass
class TradeResult:
    variant: str
    symbol: str
    instrument: str
    direction: str
    setup_type: str
    signal_time: str
    entry_time: str
    exit_time: str
    entry: float
    exit: float
    initial_stop: float
    target: float | None
    volume: float
    reason: str
    gross: float
    commission: float
    swap: float
    net: float
    risk_money: float
    r: float
    hold_min: float


@dataclass
class SimResult:
    trades: list[TradeResult]
    equity: pd.Series                 # equity at every bar close where it was recorded
    rejected: Counter = field(default_factory=Counter)
    start_equity: float = 0.0
    warnings: list[str] = field(default_factory=list)


def swap_per_lot_night(spec: SymbolSpec, buy: bool) -> float | None:
    v = spec.swap_long if buy else spec.swap_short
    if spec.swap_mode == 0 or v == 0:
        return 0.0
    if spec.swap_mode == 1:                       # points
        return v * spec.point * spec.money_per_unit
    if spec.swap_mode in (2, 3):                  # symbol / margin currency (USD here)
        return v * spec.money_per_unit / spec.contract_size
    if spec.swap_mode == 4:                       # deposit (account) currency
        return v
    return None                                   # interest-based modes: not modelled


def simulate(signals: list[SignalRecord], bars: dict[str, pd.DataFrame],
             specs: dict[str, SymbolSpec], start_equity: float, costs: Costs = Costs(),
             rules: RiskRules = RiskRules(), mgmt: Management = Management(),
             atr_m15: dict[str, pd.Series] | None = None, server_offset_min: int = 0,
             dst_rule: str = "none", end: datetime | None = None) -> SimResult:
    warnings: list[str] = []
    for sym, spec in specs.items():
        if spec.tick_value <= 0 or spec.tick_size <= 0:
            raise ValueError(f"{sym}: tick value/size must be positive to size trades")
        if costs.include_swap and swap_per_lot_night(spec, True) is None:
            warnings.append(f"{sym}: swap mode {spec.swap_mode} not modelled (swap = 0)")

    by_entry: dict[pd.Timestamp, list[SignalRecord]] = {}
    for s in signals:
        if s.rejection is None and s.target is not None:
            by_entry.setdefault(pd.Timestamp(s.signal_time) + STEP, []).append(s)

    times = sorted(set().union(*[set(df.index) for df in bars.values()]))
    if end is not None:
        times = [t for t in times if t < end]
    rows = {sym: df.to_dict("index") for sym, df in bars.items()}

    balance = start_equity
    open_: list[Position] = []
    trades: list[TradeResult] = []
    rejected: Counter = Counter()
    curve: dict[pd.Timestamp, float] = {}
    day, day_start_eq, consecutive, locked_day = None, start_equity, 0, None
    last_close: dict[str, dict] = {}

    def spread(sym: str, bar: dict) -> float:
        return (bar.get("spread_points") or 0) * specs[sym].point

    def floating() -> float:
        total = 0.0
        for p in open_:
            b = last_close.get(p.spec.symbol)
            if b is None:
                continue
            exit_px = b["close"] if p.buy else b["close"] + spread(p.spec.symbol, b)
            total += ((exit_px - p.entry) if p.buy else (p.entry - exit_px)) \
                * p.volume * p.spec.money_per_unit + p.swap
        return total

    def close(p: Position, t, px: float, reason: str):
        nonlocal balance, consecutive, locked_day
        gross = ((px - p.entry) if p.buy else (p.entry - px)) * p.volume * p.spec.money_per_unit
        comm = costs.commission_per_lot * p.volume
        net = gross - comm + p.swap
        balance += net
        # As live: the streak only resets on a win; a loss that makes it >= N locks the day.
        consecutive = consecutive + 1 if net < 0 else 0
        if consecutive >= rules.max_consecutive_losses:
            locked_day = t.date()
        open_.remove(p)
        trades.append(TradeResult(
            variant=p.sig.variant, symbol=p.spec.symbol, instrument=p.spec.instrument,
            direction=p.sig.direction, setup_type=p.sig.setup_type, signal_time=p.sig.signal_time,
            entry_time=p.entry_time.isoformat(), exit_time=t.isoformat(), entry=p.entry, exit=px,
            initial_stop=p.initial_stop, target=p.target, volume=p.volume, reason=reason,
            gross=round(gross, 2), commission=round(comm, 2), swap=round(p.swap, 2),
            net=round(net, 2), risk_money=round(p.risk_money, 2),
            r=round(net / p.risk_money, 3) if p.risk_money else 0.0,
            hold_min=(t - p.entry_time).total_seconds() / 60))

    for t in times:
        # -- new UTC day: reset daily loss and the losing-streak lockout reference
        if day != t.date():
            day = t.date()
            day_start_eq = balance + floating()
        equity_now = balance + floating()
        daily_loss = (day_start_eq - equity_now) / day_start_eq * 100 if day_start_eq else 0

        # -- entries at this bar's open
        for s in by_entry.get(t, []):
            sym = s.symbol
            bar = rows[sym].get(t)
            spec = specs[sym]
            if bar is None:
                rejected["no_fill_market_closed"] += 1
                continue
            buy = s.direction == "BUY"
            sp = spread(sym, bar)
            slip = costs.entry_slip_spreads * sp
            entry = bar["open"] + sp + slip if buy else bar["open"] - slip
            stop, target = s.stop, s.target
            inside = (stop < entry < target) if buy else (target < entry < stop)
            if not inside:
                rejected["price_moved_past_levels"] += 1
                continue
            if abs(target - entry) / abs(entry - stop) < rules.min_rr:
                rejected["live_rr_below_min"] += 1
                continue
            if locked_day == day:
                rejected["consecutive_losses_lockout"] += 1
                continue
            if daily_loss >= rules.max_daily_loss_pct:
                rejected["daily_loss_limit"] += 1
                continue
            if len(open_) >= rules.max_open:
                rejected["max_open_trades"] += 1
                continue
            if sum(1 for p in open_ if p.spec.instrument == spec.instrument) \
                    >= rules.max_per_instrument:
                rejected["one_per_instrument"] += 1
                continue
            stop_slip = costs.stop_slip_spreads * sp
            per_lot = (abs(entry - stop) + stop_slip) * spec.money_per_unit \
                + costs.commission_per_lot
            budget = equity_now * rules.risk_pct / 100
            vol = math.floor(budget / per_lot / spec.volume_step + 1e-9) * spec.volume_step
            vol = round(min(vol, spec.volume_max), 8)
            if vol < spec.volume_min:
                rejected["min_volume_over_budget"] += 1
                continue
            risk = per_lot * vol
            open_risk = sum(p.risk_money for p in open_)
            if (open_risk + risk) / equity_now * 100 > rules.max_open_risk_pct + 1e-9:
                rejected["portfolio_open_risk"] += 1
                continue
            group = CORRELATION.get(spec.instrument)
            corr = sum(p.risk_money for p in open_ if CORRELATION.get(p.spec.instrument) == group
                       and p.buy == buy) + risk
            if corr / equity_now * 100 > rules.max_correlated_pct + 1e-9:
                rejected["correlated_risk"] += 1
                continue
            open_.append(Position(sig=s, spec=spec, buy=buy, volume=vol, entry_time=t,
                                  entry=entry, stop=stop, initial_stop=stop, target=target,
                                  risk_money=risk))

        # -- exits during this bar, then management at its close
        for p in list(open_):
            bar = rows[p.spec.symbol].get(t)
            if bar is None:
                continue
            sym = p.spec.symbol
            sp = spread(sym, bar)
            o, h, low = bar["open"], bar["high"], bar["low"]
            slip = costs.stop_slip_spreads * sp
            if costs.include_swap:
                srv_day = (t + timedelta(minutes=offset_at(server_offset_min, dst_rule,
                                                           t.to_pydatetime()))).date()
                if p.last_server_day is None:
                    p.last_server_day = srv_day
                while p.last_server_day < srv_day:
                    d = p.last_server_day
                    if d.weekday() < 5:
                        mult = 3 if d.weekday() == p.spec.rollover3 else 1
                        p.swap += (swap_per_lot_night(p.spec, p.buy) or 0) * p.volume * mult
                    p.last_server_day = d + timedelta(days=1)
            if p.buy:
                if o <= p.stop:
                    close(p, t, o - slip, "stop_gap")
                elif low <= p.stop:
                    close(p, t, p.stop - slip, "stop_loss")
                elif p.target is not None and o >= p.target:
                    close(p, t, o, "take_profit_gap")
                elif p.target is not None and h >= p.target:
                    close(p, t, p.target, "take_profit")
            else:
                if o + sp >= p.stop:
                    close(p, t, o + sp + slip, "stop_gap")
                elif h + sp >= p.stop:
                    close(p, t, p.stop + slip, "stop_loss")
                elif p.target is not None and o + sp <= p.target:
                    close(p, t, o + sp, "take_profit_gap")
                elif p.target is not None and low + sp <= p.target:
                    close(p, t, p.target, "take_profit")
            if p in open_:
                _manage(p, bar, sp, mgmt, atr_m15, t)
            last_close[sym] = bar
        for sym, df_rows in rows.items():
            if t in df_rows:
                last_close[sym] = df_rows[t]
        curve[t] = balance + floating()

    # Signals whose entry bar never came (market closed, data ended) expired unfilled.
    seen_times = set(times)
    for entry_t, sigs_at in by_entry.items():
        if entry_t not in seen_times and (end is None or entry_t < end) and (
                not times or entry_t <= times[-1] + STEP):
            rejected["no_fill_market_closed"] += len(sigs_at)

    for p in list(open_):
        b = last_close[p.spec.symbol]
        px = b["close"] if p.buy else b["close"] + spread(p.spec.symbol, b)
        close(p, times[-1], px, "end_of_test")
    eq = pd.Series(curve, dtype=float)
    return SimResult(trades, eq, rejected, start_equity, warnings)


def _manage(p: Position, bar: dict, sp: float, m: Management, atr_m15, t) -> None:
    risk_px = abs(p.entry - p.initial_stop)
    c = bar["close"]
    if m.break_even and not p.be_done:
        fav = (bar["high"] - p.entry) if p.buy else (p.entry - (bar["low"] + sp))
        if fav >= m.be_trigger_r * risk_px:
            off = m.be_offset_points * p.spec.point
            new = p.entry + off if p.buy else p.entry - off
            if (p.buy and new > p.stop) or (not p.buy and new < p.stop):
                p.stop = new
            p.be_done = True
    if m.trailing and atr_m15 is not None:
        s = atr_m15.get(p.spec.symbol)
        if s is not None:
            a = s.asof(t)
            if a == a and a:      # not NaN
                new = c - m.trail_atr_mult * a if p.buy else c + sp + m.trail_atr_mult * a
                if (p.buy and new > p.stop) or (not p.buy and new < p.stop):
                    p.stop = new
