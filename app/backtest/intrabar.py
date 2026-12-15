"""Backtest of `early_entry` on 1-minute bars (docs/EARLY_ENTRY_PLAN.md).

1. `contexts`: at every M5 close, the Opportunity the strategy would hold, from bars completed
   by then. Slow; independent of triggers and costs, so it is computed once and saved.
2. `entries`: walk the M1 bars after each M5 close and fire the triggers. Each variant takes one
   entry per opportunity.
3. `outcome`: follow a trade on M1 bars to its stop or target.
4. `one_at_a_time`: drop trades that overlap an open one on the same instrument, as the live
   limit of one position per instrument would.

Bars are bid prices. A BUY pays the spread on entry; a SELL's stop and target trigger on the ask.
A bar that touches both stop and target counts as the stop. R includes spread, slippage and swap.
"""

from dataclasses import dataclass
from datetime import timedelta

import numpy as np
import pandas as pd

from app.analysis.engine import MIN_BARS, TechnicalAnalysisEngine
from app.analysis.interfaces import MultiTimeframeView
from app.analysis.mtf import DIRECTIONAL, combine_htf
from app.analysis.service import ANALYSIS_BARS
from app.backtest.signals import LazyAnalyses
from app.domain import Timeframe
from app.market_data.servertime import offset_at
from app.market_data.service import TF_SECONDS
from app.strategies import early_entry as ee
from app.strategies.interfaces import SymbolContext
from app.strategies.mtf_price_action import MtfPriceActionStrategy

M1_NS = 60 * 1_000_000_000
MAX_FILL_DELAY_NS = 2 * M1_NS        # a later next bar means the market closed: no fill
MARKET_CLOSED_NS = 15 * M1_NS        # a longer pause between M5 closes ends an opportunity


@dataclass(frozen=True)
class Fills:
    point: float
    entry_slip_spreads: float = 0.5
    stop_slip_spreads: float = 1.0
    swap_long_points: float = 0.0    # per night, in points (MT5 swap mode 1)
    swap_short_points: float = 0.0
    rollover3: int = 2               # Python weekday charged three times
    server_offset_min: int = 0
    dst_rule: str = "none"


@dataclass
class Trade:
    variant: str
    key: str
    direction: str
    setup_type: str
    entry_i: int                     # M1 bar of the fill
    entry_time: str
    entry: float                     # real prices, not long space
    stop: float
    target: float
    rr: float
    exit_i: int = -1
    exit_time: str = ""
    exit: float = 0.0
    reason: str = ""
    r: float = 0.0


class M1:
    """Completed 1-minute bars as arrays, with a Wilder ATR(14) known at each bar's close."""

    def __init__(self, df: pd.DataFrame):
        self.t = df.index.as_unit("ns").asi8
        self.o, self.h, self.l, self.c = (df[k].to_numpy(float)
                                          for k in ("open", "high", "low", "close"))
        self.spread_points = df["spread_points"].to_numpy(float)
        prev = np.r_[self.c[0], self.c[:-1]]
        tr = np.maximum(self.h, prev) - np.minimum(self.l, prev)
        self.atr = pd.Series(tr).ewm(alpha=1 / 14, adjust=False, min_periods=14).mean() \
            .fillna(0).to_numpy()

    def time(self, i: int) -> str:
        return pd.Timestamp(self.t[i], tz="UTC").isoformat()


def contexts(full: dict[Timeframe, pd.DataFrame], ctx: SymbolContext, start, end, offset: int,
             rule: str, engine: TechnicalAnalysisEngine,
             strict: MtfPriceActionStrategy) -> list[ee.Opportunity | None]:
    """One item per M5 close in [start, end) that has an opportunity, and a None wherever a run
    of them ends, so an opportunity that was interrupted can be told from one that continues."""
    m5 = full[Timeframe.M5]
    closes = {tf: df.index + pd.Timedelta(seconds=TF_SECONDS[tf]) for tf, df in full.items()}
    out: list[ee.Opportunity | None] = []
    cache: dict = {}
    for t in m5.index[(m5.index >= start) & (m5.index < end)]:
        now = t + timedelta(minutes=5)
        frames = {}
        for tf, df in full.items():
            pos = closes[tf].searchsorted(now, side="right")
            frames[tf] = df.iloc[max(0, pos - ANALYSIS_BARS):pos]
        o = None
        if all(len(f) >= MIN_BARS for f in frames.values()):
            a = LazyAnalyses(frames, engine, offset, rule, cache)
            bias, why = combine_htf(a[Timeframe.D1].bias, a[Timeframe.H4].bias,
                                    a[Timeframe.H1].bias, strict.p["htf_alignment"])
            if bias in DIRECTIONAL:
                view = MultiTimeframeView(a, bias, True, frames, why)
                got = ee.prepare(view, ctx, now.to_pydatetime(), strict)
                o = got if isinstance(got, ee.Opportunity) else None
        if o is not None or (out and out[-1] is not None):
            out.append(o)
        if len(cache) > 20000:
            cut = t - pd.Timedelta(days=2)
            for k in [k for k in cache if k[0] in (Timeframe.M5, Timeframe.M15) and k[1] < cut]:
                del cache[k]
    return out


def entries(opps: list[ee.Opportunity | None], m1: M1, f: Fills,
            variants: dict[str, tuple[str, bool]] = ee.VARIANTS) -> tuple[list[Trade], dict]:
    trades: list[Trade] = []
    counts: dict[str, dict[str, int]] = {v: {} for v in variants}
    dead: set[str] = set()
    used: set[tuple[str, str]] = set()
    cur, last_t, lowest, was_touched = None, 0, np.inf, False
    for o in opps:
        t0 = pd.Timestamp(o.as_of).value if o is not None else 0
        if cur is not None and (o is None or o.key != cur or t0 - last_t > MARKET_CLOSED_NS):
            dead.add(cur)                        # ended or replaced: it never comes back
            cur = None
        if o is None or o.key in dead:
            continue
        if o.key != cur:
            cur, lowest, was_touched = o.key, np.inf, False
        last_t = t0
        sign = 1.0 if o.buy else -1.0
        lo_i, hi_i = np.searchsorted(m1.t, (t0, t0 + 5 * M1_NS))
        for i in range(lo_i, hi_i):
            op, cl = sign * m1.o[i], sign * m1.c[i]
            hi, lo = (m1.h[i], m1.l[i]) if o.buy else (-m1.l[i], -m1.h[i])

            def fire(name: str, at: float, i_fill: int, low: float, price: float) -> None:
                """Enter every unused variant of this trigger. `at` is the bid, long space."""
                sp = m1.spread_points[i_fill] * f.point
                entry = at + f.entry_slip_spreads * sp + (sp if o.buy else 0.0)   # noqa: B023
                lv = None
                for v, (trig, need_ema) in variants.items():
                    if trig != name or (v, o.key) in used:                        # noqa: B023
                        continue
                    if need_ema and not ee.ema_ok(o, price):                      # noqa: B023
                        counts[v]["ema"] = counts[v].get("ema", 0) + 1
                        continue
                    lv = lv or ee.levels(o, entry, low, sp)                       # noqa: B023
                    if lv.rejection:
                        counts[v][lv.rejection] = counts[v].get(lv.rejection, 0) + 1
                        continue
                    used.add((v, o.key))                                          # noqa: B023
                    counts[v]["entered"] = counts[v].get("entered", 0) + 1
                    trades.append(Trade(
                        v, o.key, o.direction, o.setup_type, i_fill,              # noqa: B023
                        m1.time(i_fill), sign * lv.entry, sign * lv.stop,         # noqa: B023
                        sign * lv.target, lv.rr))                                 # noqa: B023

            # A: a price inside this bar. Only the open is known to come before the break, so
            # the stop uses the lowest price up to the open.
            brk = ee.break_price(o)
            if hi >= brk:
                px = max(brk, op)
                fire("level_break", px, i, min(lowest, op), px)
            # B and C: known at this bar's close, filled at the next bar's open.
            lowest = min(lowest, lo)
            was_touched = was_touched or ee.touched(o, lo)
            if ee.invalidated(o, cl):
                dead.add(o.key)
                cur = None
                break
            j = i + 1
            if j >= len(m1.t) or m1.t[j] - m1.t[i] > MAX_FILL_DELAY_NS:
                continue
            nxt = sign * m1.o[j]
            if ee.momentum(o, op, hi, lo, cl, m1.atr[i]):
                fire("momentum", nxt, j, lowest, cl)
            if was_touched and ee.reclaim(o, hi, lo, cl):
                fire("reclaim", nxt, j, lowest, cl)
    return trades, counts


def _swap_price(buy: bool, t0: int, t1: int, f: Fills) -> float:
    pts = f.swap_long_points if buy else f.swap_short_points
    if not pts:
        return 0.0

    def day(ns):
        t = pd.Timestamp(ns, tz="UTC").to_pydatetime()
        return (t + timedelta(minutes=offset_at(f.server_offset_min, f.dst_rule, t))).date()
    d, last, nights = day(t0), day(t1), 0
    while d < last:
        if d.weekday() < 5:
            nights += 3 if d.weekday() == f.rollover3 else 1
        d += timedelta(days=1)
    return nights * pts * f.point


def outcome(tr: Trade, m1: M1, f: Fills, chunk: int = 2000) -> Trade:
    """Follow the trade from its entry bar, that bar included."""
    buy = tr.direction == "BUY"
    i, n = tr.entry_i, len(m1.t)
    sp_in = m1.spread_points[i] * f.point
    risk = abs(tr.entry - tr.stop) + f.stop_slip_spreads * sp_in
    while i < n:
        s = slice(i, min(n, i + chunk))
        sp = m1.spread_points[s] * f.point
        if buy:
            hit_stop, hit_tp = m1.l[s] <= tr.stop, m1.h[s] >= tr.target
        else:
            hit_stop, hit_tp = m1.h[s] + sp >= tr.stop, m1.l[s] + sp <= tr.target
        hit = np.flatnonzero(hit_stop | hit_tp)
        if len(hit):
            k = int(hit[0])
            x = i + k
            slip = f.stop_slip_spreads * sp[k]
            op = m1.o[x] + (0.0 if buy else sp[k])
            later = x > tr.entry_i                # a gap needs an earlier bar in the trade
            if hit_stop[k]:
                gap = later and (op <= tr.stop if buy else op >= tr.stop)
                px = op if gap else tr.stop
                tr.exit, tr.reason = (px - slip if buy else px + slip), "stop"
            else:
                gap = later and (op >= tr.target if buy else op <= tr.target)
                tr.exit, tr.reason = (op if gap else tr.target), "target"
            break
        i += chunk
    else:
        x = n - 1
        tr.exit = m1.c[x] + (0.0 if buy else m1.spread_points[x] * f.point)
        tr.reason = "end_of_data"
    tr.exit_i, tr.exit_time = x, m1.time(x)
    pnl = (tr.exit - tr.entry) if buy else (tr.entry - tr.exit)
    tr.r = float((pnl + _swap_price(buy, m1.t[tr.entry_i], m1.t[x], f)) / risk)
    return tr


def one_at_a_time(trades: list[Trade]) -> list[Trade]:
    out, busy_until = [], -1
    for t in sorted(trades, key=lambda t: t.entry_i):
        if t.entry_i > busy_until:
            out.append(t)
            busy_until = t.exit_i
    return out


def strict_trades(signals, m1: M1, f: Fills, variant: str, min_rr: float = 2.0) -> list[Trade]:
    """The strict strategy's signals (Stage A records) filled at the first M1 open after the M5
    close, with the same costs and the live engine's re-check of levels and R:R at the fill."""
    out = []
    for s in signals:
        if s.variant != variant or s.rejection or s.target is None:
            continue
        t0 = pd.Timestamp(s.signal_time).value + 5 * M1_NS
        i = int(np.searchsorted(m1.t, t0))
        if i >= len(m1.t) or m1.t[i] - t0 > MAX_FILL_DELAY_NS:
            continue
        sp, buy = m1.spread_points[i] * f.point, s.direction == "BUY"
        slip = f.entry_slip_spreads * sp
        entry = m1.o[i] + sp + slip if buy else m1.o[i] - slip
        if not (s.stop < entry < s.target if buy else s.target < entry < s.stop):
            continue
        rr = abs(s.target - entry) / abs(entry - s.stop)
        if rr < min_rr:
            continue
        out.append(Trade(variant, ee.opportunity_key(s.symbol, s.direction, s.setup_type,
                                                     pd.Timestamp(s.uid.rsplit(":", 1)[1])),
                         s.direction, s.setup_type, i, m1.time(i), entry, s.stop, s.target, rr))
    return out
