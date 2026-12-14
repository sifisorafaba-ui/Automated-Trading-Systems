"""Performance statistics, with the uncertainty that small samples carry.

Expectancy in R comes with a 95% bootstrap confidence interval and a t-statistic: with a few
dozen trades the interval is usually wide enough to include zero, and the report says so.
"""

import math
import random
from collections.abc import Iterable

import pandas as pd

from app.backtest.simulator import TradeResult


def max_drawdown_pct(equity: pd.Series) -> float:
    if equity.empty:
        return 0.0
    peak = equity.cummax()
    return float(((peak - equity) / peak).max() * 100)


def bootstrap_ci(values: list[float], n: int = 5000, seed: int = 7) -> tuple[float, float] | None:
    if len(values) < 5:
        return None
    rng = random.Random(seed)
    means = sorted(sum(rng.choices(values, k=len(values))) / len(values) for _ in range(n))
    return means[int(0.025 * n)], means[int(0.975 * n) - 1]


def stats(trades: Iterable[TradeResult], equity: pd.Series | None = None,
          start_equity: float | None = None) -> dict:
    t = list(trades)
    rs = [x.r for x in t]
    nets = [x.net for x in t]
    wins = [x for x in t if x.net > 0]
    losses = [x for x in t if x.net <= 0]
    gross_win = sum(x.net for x in wins)
    gross_loss = -sum(x.net for x in losses)
    streak = worst = 0
    for x in t:
        streak = streak + 1 if x.net <= 0 else 0
        worst = max(worst, streak)
    mean_r = sum(rs) / len(rs) if rs else None
    sd = (sum((r - mean_r) ** 2 for r in rs) / (len(rs) - 1)) ** 0.5 if len(rs) > 1 else None
    out = {
        "trades": len(t), "wins": len(wins), "losses": len(losses),
        "win_rate": round(len(wins) / len(t), 4) if t else None,
        "expectancy_r": round(mean_r, 3) if mean_r is not None else None,
        "expectancy_r_ci95": (tuple(round(v, 3) for v in ci) if (ci := bootstrap_ci(rs))
                              else None),
        "t_stat": round(mean_r / (sd / math.sqrt(len(rs))), 2) if sd else None,
        "total_r": round(sum(rs), 2),
        "avg_win_r": round(sum(x.r for x in wins) / len(wins), 2) if wins else None,
        "avg_loss_r": round(sum(x.r for x in losses) / len(losses), 2) if losses else None,
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else None,
        "net_pl": round(sum(nets), 2),
        "costs": round(sum(x.commission - x.swap for x in t), 2),
        "worst_losing_streak": worst,
        "avg_hold_hours": round(sum(x.hold_min for x in t) / len(t) / 60, 1) if t else None,
    }
    if equity is not None and len(equity) and start_equity:
        out["return_pct"] = round((equity.iloc[-1] - start_equity) / start_equity * 100, 2)
        out["max_drawdown_pct"] = round(max_drawdown_pct(equity), 2)
        daily = equity.resample("1D").last().dropna().pct_change().dropna()
        out["sharpe_daily_annualised"] = round(float(daily.mean() / daily.std() * math.sqrt(252)),
                                               2) if len(daily) > 5 and daily.std() > 0 else None
    return out


def breakdown(trades: list[TradeResult], key) -> dict[str, dict]:
    groups: dict[str, list[TradeResult]] = {}
    for x in trades:
        groups.setdefault(key(x), []).append(x)
    return {k: stats(v) for k, v in sorted(groups.items())}


def verdict(s: dict) -> str:
    """Plain-language reading of a result, deliberately cautious."""
    if not s["trades"]:
        return "No trades: nothing can be concluded."
    ci = s["expectancy_r_ci95"]
    if s["trades"] < 30:
        return (f"Only {s['trades']} trades: far too few to judge. Treat any figure here as "
                "noise.")
    if ci and ci[0] > 0:
        return (f"Positive expectancy ({s['expectancy_r']}R per trade) with the 95% interval "
                f"{ci} above zero. Promising, but confirm out of sample and on demo.")
    if ci and ci[1] < 0:
        return (f"Negative expectancy ({s['expectancy_r']}R per trade) with the 95% interval "
                f"{ci} below zero: the strategy loses money in this test.")
    return (f"Expectancy {s['expectancy_r']}R per trade but the 95% interval {ci} includes "
            "zero: no evidence of an edge either way.")
