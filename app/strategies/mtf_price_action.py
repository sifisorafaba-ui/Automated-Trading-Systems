"""Strategy `mtf_price_action`, rules version mtf-1.0.

Decision chain (every step must pass; the first failure is the NoTrade reason):

1. data     All five timeframes analysed, enough bars, newest bar fresh.
2. htf      D1/H4/H1 direction agrees (see app/analysis/mtf.py). Direction = BUY or SELL.
3. setup    On M15, within the last `setup_lookback_m15` bars, one of:
            * bos_retest: a BOS/CHoCH in the trade direction, then a bar that returns to the
              broken level (within `retest_tolerance_atr` x M15 ATR) and closes back beyond it;
            * zone_rejection: a bar that dips into a support zone (H4/H1/M15 swing zones and
              reference levels such as previous-day low) and closes back above it with a
              bullish pin bar, rejection or engulfing candle (mirror for SELL).
            The setup is void if any later M15 close goes back through its level.
4. trigger  The latest M5 bar, completed after the setup bar, shows a confirmation pattern
            (breakout, engulfing, pin bar, momentum or rejection in the trade direction) and,
            by default, closes on the trade side of the M5 EMA20.
5. levels   Entry = M5 close (+ spread for a BUY, which fills at the ask).
            Stop = beyond the setup's extreme by `atr_stop_buffer_mult` x M15 ATR (+ spread
            for a SELL), widened to at least `min_stop_atr_m15` x M15 ATR and the broker's
            minimum stop distance; rejected if wider than `max_stop_atr_h1` x H1 ATR.
            Target = the largest configured R multiple (default 3R, then 2R) that is reached
            before the nearest opposing H4/H1 zone or reference level (previous day/week,
            session high/low: the liquidity), less a buffer. Minor M15 swings don't cap it.
            Rejected if no target of at least the minimum R:R fits.

SELL is evaluated by mirroring prices (p -> -p) so the same code path serves both directions.
"""

import dataclasses
import math
from datetime import datetime, timedelta
from decimal import Decimal

import pandas as pd

from app.analysis.interfaces import MultiTimeframeView, StructureEvent, Zone
from app.analysis.patterns import patterns_at
from app.domain import Bias, Direction, Timeframe, ZoneType
from app.market_data.service import TF_SECONDS, is_fresh
from app.strategies.interfaces import NoTrade, SignalCandidate, SymbolContext

NAME = "mtf_price_action"
RULES_VERSION = "mtf-1.0"

DEFAULTS = {
    "htf_alignment": "strict",
    "setup_lookback_m15": 12,
    "retest_tolerance_atr": 0.25,
    "setup_types": ["bos_retest", "zone_rejection"],
    "zone_timeframes": ["H4", "H1", "M15"],       # zones a setup may react to
    "obstacle_timeframes": ["H4", "H1"],          # zones (+ their reference levels) that cap
                                                  # the target; minor M15 swings do not
    "trigger_patterns": ["breakout", "engulfing", "pin_bar", "momentum", "rejection"],
    "require_m5_ema20": True,
    "atr_stop_buffer_mult": 0.25,
    "min_stop_atr_m15": 0.5,
    "max_stop_atr_h1": 2.0,
    "risk_reward_targets": [2.0, 3.0],
    "obstacle_buffer_atr": 0.1,
    "require_fresh_data": True,
}

SETUP_PATTERNS = ("bullish_pin_bar", "bullish_rejection", "bullish_engulfing")
TRIGGER_NAMES = {"breakout": "breakout_bullish", "engulfing": "bullish_engulfing",
                 "pin_bar": "bullish_pin_bar", "momentum": "bullish_momentum",
                 "rejection": "bullish_rejection"}


# ---- mirroring: evaluate SELL as a BUY on negated prices -------------------------------
def _mirror_frame(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out["open"], out["close"] = -df["open"], -df["close"]
    out["high"], out["low"] = -df["low"], -df["high"]
    return out


def _mirror_zone(z: Zone) -> Zone:
    flipped = ZoneType.SUPPORT if z.zone_type is ZoneType.RESISTANCE else ZoneType.RESISTANCE
    return dataclasses.replace(z, zone_type=flipped, price_low=-z.price_high,
                               price_high=-z.price_low)


def _mirror_event(e: StructureEvent) -> StructureEvent:
    d = Direction.SELL if e.direction is Direction.BUY else Direction.BUY
    return dataclasses.replace(e, direction=d, level=-e.level)


def _swap_pattern(name: str) -> str:
    if "bullish" in name:
        return name.replace("bullish", "bearish")
    return name.replace("bearish", "bullish")


def _ts(t) -> str:
    return pd.Timestamp(t).isoformat()


class MtfPriceActionStrategy:
    name = NAME

    def __init__(self, version: int = 1, parameters: dict | None = None):
        self.version = version
        self.p = {**DEFAULTS, **{k: v for k, v in (parameters or {}).items() if k in DEFAULTS}}

    # ------------------------------------------------------------------------------------
    def evaluate(self, view: MultiTimeframeView, ctx: SymbolContext, now: datetime,
                 parameters: dict | None = None) -> SignalCandidate | NoTrade:
        p = {**self.p, **(parameters or {})}
        # `a` may be lazy (backtests): M15/M5 analyses are only touched after the HTF check.
        a = view.by_timeframe

        def as_of(tf: Timeframe):
            f = view.frames.get(tf)
            return f.index[-1] if f is not None and len(f) else a[tf].as_of

        h1_a = a[Timeframe.H1]
        base = {"rules_version": RULES_VERSION, "htf": {
            "d1": a[Timeframe.D1].bias.value, "h4": a[Timeframe.H4].bias.value,
            "h1": h1_a.bias.value, "combined": view.htf_bias.value, "reason": view.reason},
            "as_of": {tf.value: _ts(as_of(tf)) for tf in Timeframe}}

        # 1. data
        if p["require_fresh_data"]:
            stale = [tf.value for tf in Timeframe
                     if not is_fresh(as_of(tf), tf, now, server_offset_min=ctx.server_offset_min,
                                     dst_rule=ctx.dst_rule)]
            if stale:
                return NoTrade("stale_data", "data", {**base, "stale": stale})

        # 2. htf
        if not view.aligned:
            return NoTrade("htf_not_aligned", "htf", base)

        m15_a, m5_a = a[Timeframe.M15], a[Timeframe.M5]
        atr_m15 = m15_a.indicators.get("atr14")
        atr_h1 = h1_a.indicators.get("atr14")
        frames_ok = all(not view.frames[tf][["open", "high", "low", "close"]].iloc[-1].isna().any()
                        for tf in (Timeframe.M15, Timeframe.M5))
        if not atr_m15 or not atr_h1 or not frames_ok:
            return NoTrade("insufficient_data", "data", base)
        direction = Direction.BUY if view.htf_bias is Bias.BULLISH else Direction.SELL
        buy = direction is Direction.BUY
        sign = 1.0 if buy else -1.0

        m15 = view.frames[Timeframe.M15]
        m5 = view.frames[Timeframe.M5]
        events = [e if buy else _mirror_event(e) for e in m15_a.events]
        zones = [z if buy else _mirror_zone(z)
                 for tf_name in p["zone_timeframes"] for z in a[Timeframe(tf_name)].zones]
        blockers = [z if buy else _mirror_zone(z)
                    for tf_name in p["obstacle_timeframes"] for z in a[Timeframe(tf_name)].zones]
        if not buy:
            m15, m5 = _mirror_frame(m15), _mirror_frame(m5)
        spread = float(m5["spread_points"].iloc[-1] or 0) * ctx.point \
            if "spread_points" in m5 else 0.0

        # 3. setup
        setup = self._find_setup(m15, events, zones, atr_m15, p)
        if setup is None:
            return NoTrade("no_m15_setup", "setup", {**base, "direction": direction.value})
        info = {**base, "direction": direction.value, "setup": self._public(setup, sign)}

        # 4. trigger
        last5 = m5.iloc[-1]
        last5_time = m5.index[-1]
        setup_done = setup["time"] + timedelta(seconds=TF_SECONDS[Timeframe.M15])
        if last5_time < setup_done:
            return NoTrade("waiting_for_m5_trigger", "trigger",
                           {**info, "why": "setup bar not complete on M5 yet"})
        m5_patterns = [pt if buy else _swap_pattern(pt) for pt in m5_a.patterns]
        wanted = {TRIGGER_NAMES[k] for k in p["trigger_patterns"]}
        hits = sorted(wanted.intersection(m5_patterns))
        ema20 = m5_a.indicators.get("ema20")
        ema_ok = ema20 is not None and float(last5["close"]) > sign * ema20
        if not hits or (p["require_m5_ema20"] and not ema_ok) \
                or float(last5["close"]) <= setup["invalid_level"]:
            return NoTrade("waiting_for_m5_trigger", "trigger", {
                **info, "m5_patterns": m5_a.patterns, "m5_close_beyond_ema20": ema_ok})

        # 5. levels (long space: entry above stop, target above entry)
        entry = float(last5["close"]) + (spread if buy else 0.0)
        stop = setup["extreme"] - p["atr_stop_buffer_mult"] * atr_m15 - (0.0 if buy else spread)
        notes = []
        min_risk = max(p["min_stop_atr_m15"] * atr_m15, ctx.stops_level_points * ctx.point)
        if entry - stop < min_risk:
            stop = entry - min_risk
            notes.append("stop widened to the minimum distance")
        risk = entry - stop
        max_risk = p["max_stop_atr_h1"] * atr_h1

        obstacles = sorted((z for z in blockers if z.price_low > entry),
                           key=lambda z: z.price_low)
        nearest = obstacles[0] if obstacles else None
        limit = (nearest.price_low - p["obstacle_buffer_atr"] * atr_m15
                 - (0.0 if buy else spread)) if nearest else math.inf
        min_rr = float(ctx.min_risk_reward)
        targets = sorted((t for t in p["risk_reward_targets"] if t >= min_rr), reverse=True)
        chosen = next((t for t in targets if entry + t * risk <= limit), None)

        rejection = None
        if risk > max_risk:
            rejection = f"stop_too_wide: {risk / atr_h1:.2f} x H1 ATR > {p['max_stop_atr_h1']}"
        elif not targets:
            rejection = f"no_target: no configured R target reaches the minimum {min_rr}R"
        elif chosen is None:
            room = (limit - entry) / risk
            rejection = (f"target_blocked: nearest {nearest.source} zone leaves "
                         f"{room:.2f}R, need {min_rr}R")
        tp = entry + chosen * risk if chosen is not None else None

        confirmations = self._confirmations(view, setup, hits, ema_ok, m5_a, buy, p)
        levels = {"entry": sign * entry, "stop": sign * stop,
                  "take_profit": sign * tp if tp is not None else None,
                  "risk_price": risk, "rr": chosen, "atr_m15": atr_m15, "atr_h1": atr_h1,
                  "spread": spread, "max_risk_price": max_risk,
                  "nearest_obstacle": self._zone_public(nearest, sign) if nearest else None,
                  "notes": notes}
        uid = f"{NAME}:v{self.version}:{ctx.symbol}:{direction.value}:" \
              f"{pd.Timestamp(setup['time']):%Y%m%dT%H%M}"
        if rejection:
            uid += f":rej:{pd.Timestamp(last5_time):%Y%m%dT%H%M}"
        return SignalCandidate(
            signal_uid=uid, direction=direction, setup_type=setup["type"],
            setup_time=pd.Timestamp(setup["time"]).to_pydatetime(),
            trigger_timeframe=Timeframe.M5,
            trigger_bar_time=pd.Timestamp(last5_time).to_pydatetime(),
            entry_price=self._dec(sign * entry, ctx), stop_loss=self._dec(sign * stop, ctx),
            take_profit=self._dec(sign * tp, ctx) if tp is not None else None,
            risk_reward=Decimal(str(chosen)) if chosen is not None else None,
            m15_setup_confirmed=True, m5_entry_confirmed=True,
            score=Decimal(len(confirmations)), rejection_reason=rejection,
            decision_inputs={**info, "trigger": {"time": _ts(last5_time), "patterns": hits,
                                                 "m5_close_beyond_ema20": ema_ok},
                             "levels": levels, "confirmations": confirmations,
                             "parameters": p})

    # ---- setup search (long space) -----------------------------------------------------
    def _find_setup(self, m15: pd.DataFrame, events: list[StructureEvent], zones: list[Zone],
                    atr: float, p: dict) -> dict | None:
        window = m15.iloc[-p["setup_lookback_m15"]:]
        start = window.index[0]
        tol = p["retest_tolerance_atr"] * atr
        found = []
        if "bos_retest" in p["setup_types"]:
            s = self._bos_retest(m15, events, start, tol)
            if s:
                found.append(s)
        if "zone_rejection" in p["setup_types"]:
            s = self._zone_rejection(m15, window, zones, atr, tol)
            if s:
                found.append(s)
        if not found:
            return None
        return max(found, key=lambda s: (s["time"], s["type"] == "bos_retest"))

    @staticmethod
    def _bos_retest(m15, events, start, tol) -> dict | None:
        ups = [e for e in events if e.direction is Direction.BUY and e.time >= start]
        if not ups:
            return None
        e = ups[-1]
        level = e.level
        after = m15[m15.index > e.time]
        if (after["close"] < level - tol).any():
            return None  # failed breakout: closed back through the level
        hit = after[(after["low"] <= level + tol) & (after["close"] > level)]
        if hit.empty:
            return None
        t = hit.index[0]
        since = m15[m15.index >= t]
        return {"type": "bos_retest", "time": t, "level": level, "event": e.kind,
                "event_time": e.time, "extreme": float(since["low"].min()),
                "invalid_level": level - tol}

    @staticmethod
    def _zone_rejection(m15, window, zones, atr, tol) -> dict | None:
        for t in reversed(window.index):
            i = m15.index.get_loc(t)
            pats = [x for x in patterns_at(m15, i, atr) if x in SETUP_PATTERNS]
            if not pats:
                continue
            bar = m15.iloc[i]
            touched = [z for z in zones
                       if bar["low"] <= z.price_high + tol and bar["close"] > z.price_high
                       and bar["low"] >= z.price_low - tol]
            if not touched:
                continue
            z = max(touched, key=lambda z: (z.strength, z.price_high))
            later = m15[m15.index > t]
            if (later["close"] < z.price_low).any():
                return None  # newest rejection already failed
            since = m15[m15.index >= t]
            return {"type": "zone_rejection", "time": t, "zone": z, "patterns": pats,
                    "extreme": float(min(since["low"].min(), z.price_low)),
                    "invalid_level": z.price_low}
        return None

    # ---- helpers ------------------------------------------------------------------------
    @staticmethod
    def _confirmations(view, setup, hits, ema_ok, m5_a, buy, p) -> list[str]:
        out = []
        if p["htf_alignment"] == "strict":
            out.append("d1_h4_h1_agree")
        trend = Bias.BULLISH if buy else Bias.BEARISH
        if view.by_timeframe[Timeframe.M15].trend is trend:
            out.append("m15_trend_with_htf")
        if ema_ok:
            out.append("m5_close_beyond_ema20")
        if len(hits) >= 2:
            out.append("multiple_m5_patterns")
        if setup["type"] == "zone_rejection" and setup["zone"].strength >= 2:
            out.append("zone_tested_2plus")
        rsi = m5_a.indicators.get("rsi14")
        if rsi is not None and ((buy and rsi < 70) or (not buy and rsi > 30)):
            out.append("m5_rsi_not_stretched")
        return out

    @staticmethod
    def _zone_public(z: Zone, sign: float) -> dict:
        lo, hi = sorted((sign * z.price_low, sign * z.price_high))
        return {"source": z.source, "low": lo, "high": hi, "strength": z.strength}

    def _public(self, s: dict, sign: float) -> dict:
        out = {"type": s["type"], "time": _ts(s["time"]), "extreme": sign * s["extreme"],
               "invalid_level": sign * s["invalid_level"]}
        if s["type"] == "bos_retest":
            out.update(level=sign * s["level"], event=s["event"],
                       event_time=_ts(s["event_time"]))
        else:
            out.update(zone=self._zone_public(s["zone"], sign),
                       patterns=[pt if sign > 0 else _swap_pattern(pt) for pt in s["patterns"]])
        return out

    @staticmethod
    def _dec(x: float, ctx: SymbolContext) -> Decimal:
        return Decimal(str(round(x, ctx.digits)))
