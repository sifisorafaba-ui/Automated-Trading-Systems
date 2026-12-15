"""Strategy `early_entry`, rules early-1.0: enter while an M5 bar is still forming.

Rules, variants and pass mark: docs/EARLY_ENTRY_PLAN.md. Pure functions, shared by the intrabar
backtest and any later live evaluator. Not connected to the worker: it cannot place orders.

An `Opportunity` is prepared from completed bars by the strict strategy's own checks (data, HTF
alignment, M15 setup). It is not a signal. A trigger on 1-minute data turns it into an entry.

All prices in an Opportunity are in "long space": a SELL is held as a BUY on negated prices, as
in the strict strategy.
"""

import math
from dataclasses import asdict, dataclass
from datetime import datetime

import pandas as pd

from app.analysis.interfaces import MultiTimeframeView
from app.domain import Bias, Direction, Timeframe
from app.strategies.interfaces import NoTrade, SymbolContext
from app.strategies.mtf_price_action import (
    MtfPriceActionStrategy,
    _mirror_event,
    _mirror_frame,
    _mirror_zone,
)

NAME = "early_entry"
RULES_VERSION = "early-1.0"
TRIGGERS = ("level_break", "momentum", "reclaim")
# The only variants that are tested: each trigger with and without the M5 EMA20 filter.
VARIANTS = {f"{t}{'_ema' if ema else ''}": (t, ema) for t in TRIGGERS for ema in (True, False)}

BREAK_BUFFER_ATR = 0.05          # x M15 ATR beyond the last completed M5 high
MOMENTUM_BODY = 0.6              # body / range of the M1 bar
MOMENTUM_RANGE_ATR = 1.5         # M1 range / M1 ATR(14)
RECLAIM_TOLERANCE_ATR = 0.25     # x M15 ATR around the setup level or zone
RECLAIM_CLOSE = 0.6              # the close is in the top 40% of the M1 range


@dataclass(frozen=True)
class Opportunity:
    key: str                     # symbol:direction:setup type:setup bar, shared with strict
    direction: str
    setup_type: str
    setup_time: str
    as_of: str                   # close time of the M5 bar it was prepared from (UTC)
    extreme: float               # lowest price since the setup bar, completed bars
    invalid_level: float
    level: float                 # broken level, or top of the zone
    atr_m15: float
    atr_h1: float
    m5_high: float               # last completed M5 bar
    m5_ema20: float
    obstacles: tuple[float, ...]  # near edges of opposing zones, ascending
    min_risk: float
    max_risk: float
    stop_buffer: float
    obstacle_buffer: float
    targets: tuple[float, ...]   # R multiples, best first

    @property
    def buy(self) -> bool:
        return self.direction == "BUY"

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Levels:
    entry: float
    stop: float
    target: float | None
    rr: float | None
    rejection: str | None


def opportunity_key(symbol: str, direction: str, setup_type: str, setup_time) -> str:
    """One identity for a setup whichever strategy trades it."""
    return f"{symbol}:{direction}:{setup_type}:{pd.Timestamp(setup_time):%Y%m%dT%H%M}"


def prepare(view: MultiTimeframeView, ctx: SymbolContext, now: datetime,
            strict: MtfPriceActionStrategy) -> Opportunity | NoTrade:
    d = strict.evaluate(view, ctx, now)
    if isinstance(d, NoTrade) and d.stage != "trigger":
        return d                                  # no valid setup by the strict rules
    p, a = strict.p, view.by_timeframe
    buy = view.htf_bias is Bias.BULLISH
    m15, m5 = view.frames[Timeframe.M15], view.frames[Timeframe.M5]
    events = list(a[Timeframe.M15].events)
    zones = [z for tf in p["zone_timeframes"] for z in a[Timeframe(tf)].zones]
    blockers = [z for tf in p["obstacle_timeframes"] for z in a[Timeframe(tf)].zones]
    if not buy:
        m15, m5 = _mirror_frame(m15), _mirror_frame(m5)
        events = [_mirror_event(e) for e in events]
        zones, blockers = [_mirror_zone(z) for z in zones], [_mirror_zone(z) for z in blockers]
    atr_m15 = a[Timeframe.M15].indicators["atr14"]
    atr_h1 = a[Timeframe.H1].indicators["atr14"]
    setup = strict._find_setup(m15, events, zones, atr_m15, p)
    ema20 = a[Timeframe.M5].indicators.get("ema20")
    if setup is None or ema20 is None:
        return NoTrade("no_m15_setup", "setup")
    direction = (Direction.BUY if buy else Direction.SELL).value
    since = m5[m5.index >= setup["time"]]
    return Opportunity(
        key=opportunity_key(ctx.symbol, direction, setup["type"], setup["time"]),
        direction=direction, setup_type=setup["type"],
        setup_time=pd.Timestamp(setup["time"]).isoformat(),
        as_of=(m5.index[-1] + pd.Timedelta(minutes=5)).isoformat(),
        extreme=min(setup["extreme"], float(since["low"].min())) if len(since)
        else setup["extreme"],
        invalid_level=setup["invalid_level"],
        level=setup["level"] if setup["type"] == "bos_retest" else setup["zone"].price_high,
        atr_m15=atr_m15, atr_h1=atr_h1, m5_high=float(m5["high"].iloc[-1]),
        m5_ema20=ema20 if buy else -ema20,
        obstacles=tuple(sorted(z.price_low for z in blockers)),
        min_risk=max(p["min_stop_atr_m15"] * atr_m15, ctx.stops_level_points * ctx.point),
        max_risk=p["max_stop_atr_h1"] * atr_h1,
        stop_buffer=p["atr_stop_buffer_mult"] * atr_m15,
        obstacle_buffer=p["obstacle_buffer_atr"] * atr_m15,
        targets=tuple(sorted((t for t in p["risk_reward_targets"]
                              if t >= float(ctx.min_risk_reward)), reverse=True)))


def levels(o: Opportunity, entry: float, lowest: float, spread: float) -> Levels:
    """Stop and target for a fill at `entry` (long space, spread and slippage included for a
    BUY), by the strict strategy's formulas. `lowest` is the lowest price so far."""
    side = 0.0 if o.buy else spread               # a SELL's stop and target trigger on the ask
    stop = min(o.extreme, lowest) - o.stop_buffer - side
    if entry - stop < o.min_risk:
        stop = entry - o.min_risk
    risk = entry - stop
    nearest = next((x for x in o.obstacles if x > entry), None)
    limit = math.inf if nearest is None else nearest - o.obstacle_buffer - side
    rr = next((t for t in o.targets if entry + t * risk <= limit), None)
    if risk > o.max_risk:
        return Levels(entry, stop, None, None, "stop_too_wide")
    if rr is None:
        return Levels(entry, stop, None, None, "target_blocked")
    return Levels(entry, stop, entry + rr * risk, rr, None)


# ---- triggers (long space) --------------------------------------------------------------
def break_price(o: Opportunity) -> float:
    return o.m5_high + BREAK_BUFFER_ATR * o.atr_m15


def ema_ok(o: Opportunity, price: float) -> bool:
    return price > o.m5_ema20


def momentum(o: Opportunity, op: float, hi: float, lo: float, cl: float, atr_m1: float) -> bool:
    rng = hi - lo
    return (rng > 0 and atr_m1 > 0 and cl > op and cl - op >= MOMENTUM_BODY * rng
            and rng >= MOMENTUM_RANGE_ATR * atr_m1 and cl > o.m5_high)


def touched(o: Opportunity, lo: float) -> bool:
    return lo <= o.level + RECLAIM_TOLERANCE_ATR * o.atr_m15


def reclaim(o: Opportunity, hi: float, lo: float, cl: float) -> bool:
    """Only meaningful once the level has been touched since the setup bar."""
    rng = hi - lo
    return rng > 0 and cl > o.level and cl - lo >= RECLAIM_CLOSE * rng


def invalidated(o: Opportunity, cl: float) -> bool:
    return cl <= o.invalid_level
