"""(3) Technical Analysis Engine: one timeframe of completed bars -> TimeframeAnalysis."""

import hashlib
import json
import math

import pandas as pd

from app.analysis.indicators import compute_all
from app.analysis.interfaces import TimeframeAnalysis
from app.analysis.patterns import patterns_at
from app.analysis.structure import (
    bias_from,
    find_breaks,
    find_swings,
    is_consolidating,
    structure_label,
)
from app.analysis.zones import nearest, reference_levels, swing_zones
from app.domain import Bias, Timeframe

VERSION = "ta-1.0"
MIN_BARS = 50

DEFAULT_PARAMS = {
    "swing_lookback": 3,
    "ema_periods": [20, 50, 200],
    "rsi_period": 14,
    "atr_period": 14,
    "range_lookback": 20,
    "range_atr_mult": 3.0,
    "zone_cluster_atr": 0.5,
    "zones_per_side": 6,
}


class InsufficientData(ValueError):
    pass


def _f(x) -> float | None:
    return None if x is None or (isinstance(x, float) and math.isnan(x)) else float(x)


class TechnicalAnalysisEngine:
    version = VERSION

    def __init__(self, params: dict | None = None):
        self.p = {**DEFAULT_PARAMS, **{k: v for k, v in (params or {}).items()
                                      if k in DEFAULT_PARAMS}}
        self.params_key = json.dumps(self.p, sort_keys=True, default=str)
        # Non-default parameters are part of the version, so stored results made with other
        # parameters never count as current. Defaults keep the plain version.
        if self.params_key != json.dumps(DEFAULT_PARAMS, sort_keys=True, default=str):
            digest = hashlib.sha256(self.params_key.encode()).hexdigest()[:8]
            self.version = f"{VERSION}+{digest}"

    def analyze(self, bars: pd.DataFrame, timeframe: Timeframe,
                server_offset_min: int = 0, dst_rule: str = "none") -> TimeframeAnalysis:
        if len(bars) < MIN_BARS:
            raise InsufficientData(f"{timeframe}: {len(bars)} bars, need {MIN_BARS}")
        df = bars
        p = self.p
        ind = compute_all(df, tuple(p["ema_periods"]), p["rsi_period"], p["atr_period"])
        last = ind.iloc[-1]
        atr_key = f"atr{p['atr_period']}"
        indicators = {col: _f(last[col]) for col in ind.columns}
        atr_last = indicators[atr_key]

        swings = find_swings(df, p["swing_lookback"])
        events, trend = find_breaks(df, swings)
        structure = structure_label(swings)
        consolidating = is_consolidating(df, atr_last, p["range_lookback"], p["range_atr_mult"])
        bias = bias_from(trend, structure, consolidating)

        close = float(df["close"].iloc[-1])
        zones = nearest(
            swing_zones(df, swings, atr_last, p["zone_cluster_atr"]) +
            reference_levels(df, timeframe, server_offset_min, dst_rule), close,
            p["zones_per_side"])

        as_of = df.index[-1]
        patterns = patterns_at(df, len(df) - 1, atr_last)
        if events and events[-1].time == as_of:
            side = "bullish" if events[-1].direction.value == "BUY" else "bearish"
            patterns.append(f"breakout_{side}")

        notes = []
        if any(v is None for k, v in indicators.items() if k.startswith("ema")):
            notes.append("warmup: not enough bars for every EMA")
        if consolidating:
            notes.append("consolidation")
        if trend is not Bias.NEUTRAL and bias is Bias.RANGING and not consolidating:
            notes.append("structure contradicts trend (post-CHoCH)")

        return TimeframeAnalysis(
            timeframe=timeframe, analyzer_version=self.version, as_of=as_of, close=close,
            bias=bias, trend=trend, structure=structure,
            last_bos=next((e for e in reversed(events) if e.kind == "BOS"), None),
            last_choch=next((e for e in reversed(events) if e.kind == "CHOCH"), None),
            swings=swings[-30:], events=events[-20:], zones=zones, indicators=indicators,
            patterns=patterns, notes=notes)
