"""Stage A: replay the strategy bar by bar and record every signal it would have produced.

* At each M5 bar the strategy sees only bars that had COMPLETED by that bar's close, cut to the
  same 1,500-bar window the live system analyses (no look-ahead).
* Analyses are computed lazily and cached per (timeframe, last bar): D1/H4/H1 change rarely,
  and M15/M5 are only analysed when the higher timeframes agree.
* Several strategy variants are evaluated in the same pass over the same analyses.
* Results are cached on disk, keyed by the data range, engine and rules versions and the
  variant parameters, so re-running a report is instant.
"""

import hashlib
import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

from app.analysis.engine import MIN_BARS, TechnicalAnalysisEngine
from app.analysis.engine import VERSION as TA_VERSION
from app.analysis.interfaces import MultiTimeframeView
from app.analysis.mtf import DIRECTIONAL, combine_htf
from app.analysis.service import ANALYSIS_BARS
from app.domain import Timeframe
from app.market_data.service import TF_SECONDS
from app.strategies.interfaces import NoTrade, SymbolContext
from app.strategies.mtf_price_action import RULES_VERSION, MtfPriceActionStrategy

STEP = timedelta(minutes=5)
CACHE_DIR = Path("data") / "backtests" / "signals"


@dataclass
class SignalRecord:
    variant: str
    symbol: str
    uid: str
    direction: str
    setup_type: str
    signal_time: str        # open time of the M5 bar whose close triggered it (UTC)
    entry: float            # signal price (bar close, + spread for BUY)
    stop: float
    target: float | None
    rr: float | None
    score: float | None
    rejection: str | None


class LazyAnalyses(Mapping):
    """by_timeframe for a MultiTimeframeView that analyses a timeframe only when asked."""

    def __init__(self, frames: dict, engine: TechnicalAnalysisEngine, offset: int, rule: str,
                 cache: dict):
        self.frames, self.engine, self.offset, self.rule, self.cache = (frames, engine, offset,
                                                                        rule, cache)

    def __getitem__(self, tf):
        df = self.frames[tf]
        key = (tf, df.index[-1])
        if key not in self.cache:
            self.cache[key] = self.engine.analyze(df, tf, self.offset, self.rule)
        return self.cache[key]

    def __iter__(self):
        return iter(Timeframe)

    def __len__(self):
        return len(Timeframe)


def _key(**parts) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:20]


def generate(full: dict[Timeframe, pd.DataFrame], ctx: SymbolContext, variants: dict[str, dict],
             start: datetime, end: datetime, offset: int, rule: str,
             engine: TechnicalAnalysisEngine, use_cache: bool = True,
             progress=None) -> tuple[list[SignalRecord], dict[str, Counter]]:
    m5 = full[Timeframe.M5]
    key = _key(symbol=ctx.symbol, start=start, end=end, ta=TA_VERSION, rules=RULES_VERSION,
               engine=engine.p, variants=variants, ctx=asdict(ctx),
               last={tf.value: str(df.index[-1]) for tf, df in full.items() if len(df)},
               n={tf.value: len(df) for tf, df in full.items()})
    path = CACHE_DIR / f"{ctx.symbol}-{key}.json"
    if use_cache and path.exists():
        data = json.loads(path.read_text())
        return ([SignalRecord(**r) for r in data["signals"]],
                {k: Counter(v) for k, v in data["reasons"].items()})

    strategies = {name: MtfPriceActionStrategy(1, params) for name, params in variants.items()}
    closes_at = {tf: df.index + pd.Timedelta(seconds=TF_SECONDS[tf]) for tf, df in full.items()}
    steps = m5.index[(m5.index >= start) & (m5.index < end)]
    cache: dict = {}
    out: list[SignalRecord] = []
    seen: set[tuple[str, str]] = set()
    reasons = {name: Counter() for name in variants}
    for n, t in enumerate(steps):
        now = t + STEP
        frames = {}
        for tf, df in full.items():
            pos = closes_at[tf].searchsorted(now, side="right")
            frames[tf] = df.iloc[max(0, pos - ANALYSIS_BARS):pos]
        if any(len(f) < MIN_BARS for f in frames.values()):
            for r in reasons.values():
                r["warmup"] += 1
            continue
        analyses = LazyAnalyses(frames, engine, offset, rule, cache)
        for name, strat in strategies.items():
            bias, why = combine_htf(analyses[Timeframe.D1].bias, analyses[Timeframe.H4].bias,
                                    analyses[Timeframe.H1].bias, strat.p["htf_alignment"])
            view = MultiTimeframeView(analyses, bias, bias in DIRECTIONAL, frames, why)
            d = strat.evaluate(view, ctx, now.to_pydatetime())
            if isinstance(d, NoTrade):
                reasons[name][d.reason] += 1
                continue
            if (name, d.signal_uid) in seen:
                reasons[name]["duplicate_setup"] += 1
                continue
            seen.add((name, d.signal_uid))
            reasons[name]["rejected" if d.rejection_reason else "signal"] += 1
            out.append(SignalRecord(
                variant=name, symbol=ctx.symbol, uid=d.signal_uid, direction=d.direction.value,
                setup_type=d.setup_type, signal_time=t.isoformat(), entry=float(d.entry_price),
                stop=float(d.stop_loss),
                target=float(d.take_profit) if d.take_profit is not None else None,
                rr=float(d.risk_reward) if d.risk_reward is not None else None,
                score=float(d.score) if d.score is not None else None,
                rejection=d.rejection_reason))
        if len(cache) > 20000:      # keep memory bounded: drop analyses of old bars
            cutoff = t - pd.Timedelta(days=2)
            for k in [k for k in cache if k[0] in (Timeframe.M5, Timeframe.M15) and k[1] < cutoff]:
                del cache[k]
        if progress and n % 2000 == 0:
            progress(n, len(steps), t)

    if use_cache:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"signals": [asdict(s) for s in out],
                                    "reasons": {k: dict(v) for k, v in reasons.items()}}))
    return out, reasons
