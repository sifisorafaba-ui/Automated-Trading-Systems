"""(4) Multi-Timeframe Analysis Engine: five per-timeframe analyses -> one view.

Higher-timeframe direction (HTF = D1, H4, H1), two modes:

* strict (default): D1, H4 and H1 must all be bullish, or all bearish.
* h4_h1: H4 and H1 must agree, and D1 must not point the other way (ranging/neutral D1 is
  accepted). Looser; only use it if backtests justify it.

Anything else -> NEUTRAL, aligned=False: the strategy will not trade.
"""

import pandas as pd

from app.analysis.engine import TechnicalAnalysisEngine
from app.analysis.interfaces import MultiTimeframeView, TimeframeAnalysis
from app.domain import Bias, Timeframe

DIRECTIONAL = (Bias.BULLISH, Bias.BEARISH)


def combine_htf(d1: Bias, h4: Bias, h1: Bias, mode: str = "strict") -> tuple[Bias, str]:
    if mode == "strict":
        if d1 == h4 == h1 and d1 in DIRECTIONAL:
            return d1, f"D1, H4 and H1 all {d1.value}"
        return Bias.NEUTRAL, f"no full agreement (D1 {d1.value}, H4 {h4.value}, H1 {h1.value})"
    if mode == "h4_h1":
        if h4 == h1 and h4 in DIRECTIONAL:
            opposite = Bias.BEARISH if h4 is Bias.BULLISH else Bias.BULLISH
            if d1 is opposite:
                return Bias.NEUTRAL, f"H4/H1 {h4.value} but D1 {d1.value}"
            return h4, f"H4 and H1 {h4.value}, D1 {d1.value}"
        return Bias.NEUTRAL, f"H4 {h4.value} and H1 {h1.value} disagree"
    raise ValueError(f"unknown htf_alignment mode {mode!r}")


def build_view(analyses: dict[Timeframe, TimeframeAnalysis],
               frames: dict[Timeframe, pd.DataFrame], mode: str = "strict") -> MultiTimeframeView:
    bias, reason = combine_htf(analyses[Timeframe.D1].bias, analyses[Timeframe.H4].bias,
                               analyses[Timeframe.H1].bias, mode)
    return MultiTimeframeView(by_timeframe=analyses, htf_bias=bias,
                              aligned=bias in DIRECTIONAL, frames=frames, reason=reason)


class MultiTimeframeEngine:
    def __init__(self, engine: TechnicalAnalysisEngine, mode: str = "strict",
                 server_offset_min: int = 0, dst_rule: str = "none"):
        self.engine, self.mode = engine, mode
        self.offset, self.rule = server_offset_min, dst_rule

    def analyze(self, frames: dict[Timeframe, pd.DataFrame]) -> MultiTimeframeView:
        analyses = {tf: self.engine.analyze(frames[tf], tf, self.offset, self.rule)
                    for tf in Timeframe}
        return build_view(analyses, frames, self.mode)
