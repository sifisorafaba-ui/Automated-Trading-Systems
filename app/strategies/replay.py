"""Replay the strategy over stored history, bar by bar, without look-ahead.

    python -m app.strategies.replay --account 3 --instrument XAUUSD --days 5

At each M5 bar the strategy sees only bars that had completed by then. Nothing is stored.
For each confirmed signal it reports whether the stop or the target was touched first on later
M5 bars (if both in one bar, counted as a loss). This is a rough preview, not the Phase 9
backtest: no spread changes, slippage, commission or swap, and fills at the signal price.
"""

import argparse
import sys
from collections import Counter
from datetime import timedelta

import pandas as pd
from sqlalchemy import select

from app.analysis.engine import MIN_BARS
from app.analysis.mtf import build_view
from app.analysis.service import ANALYSIS_BARS, engine_from_db
from app.domain import CanonicalInstrument, Direction, Timeframe
from app.market_data.servertime import rule_for
from app.market_data.service import TF_SECONDS, load_frame
from app.models import BrokerSymbol, Instrument, TradingAccount
from app.strategies.interfaces import NoTrade, SymbolContext
from app.strategies.service import min_risk_reward, strategy_from_db

STEP = timedelta(minutes=5)


def outcome(sig, m5: pd.DataFrame) -> tuple[str, float | None]:
    after = m5[m5.index > pd.Timestamp(sig.trigger_bar_time)]
    entry, sl, tp = float(sig.entry_price), float(sig.stop_loss), float(sig.take_profit)
    risk = abs(entry - sl)
    for _, bar in after.iterrows():
        if sig.direction is Direction.BUY:
            hit_sl, hit_tp = bar["low"] <= sl, bar["high"] >= tp
        else:
            hit_sl, hit_tp = bar["high"] >= sl, bar["low"] <= tp
        if hit_sl:
            return "loss", -1.0
        if hit_tp:
            return "win", abs(tp - entry) / risk
    return "open", None


def replay(db, bs: BrokerSymbol, account: TradingAccount, days: float, verbose=True):
    full = {tf: load_frame(db, bs.id, tf) for tf in Timeframe}
    m5_all = full[Timeframe.M5]
    if m5_all.empty:
        raise SystemExit("no M5 data")
    end = m5_all.index[-1]
    steps = m5_all.index[m5_all.index > end - pd.Timedelta(days=days)]
    strategy, _ = strategy_from_db(db)
    engine = engine_from_db(db)
    offset, rule = account.server_utc_offset_min or 0, rule_for(account.broker)
    ctx = SymbolContext(bs.symbol, bs.digits or 5, bs.stops_level_points or 0,
                        server_offset_min=offset, dst_rule=rule,
                        **({"min_risk_reward": r} if (r := min_risk_reward(db)) else {}))
    cache: dict[Timeframe, tuple] = {}
    reasons: Counter = Counter()
    seen, results = set(), []
    for t in steps:
        now = t + STEP
        frames, analyses = {}, {}
        for tf, df in full.items():
            done = df[df.index + pd.Timedelta(seconds=TF_SECONDS[tf]) <= now].iloc[-ANALYSIS_BARS:]
            frames[tf] = done
        if any(len(df) < MIN_BARS for df in frames.values()):
            reasons["warmup: not enough history yet"] += 1
            continue
        for tf, df_tf in frames.items():
            key = df_tf.index[-1] if len(df_tf) else None
            if tf in cache and cache[tf][0] == key:
                analyses[tf] = cache[tf][1]
            else:
                analyses[tf] = engine.analyze(df_tf, tf, offset, rule)
                cache[tf] = (key, analyses[tf])
        view = build_view(analyses, frames, strategy.p["htf_alignment"])
        d = strategy.evaluate(view, ctx, now.to_pydatetime())
        if isinstance(d, NoTrade):
            reasons[d.reason] += 1
            continue
        if d.signal_uid in seen:
            reasons["duplicate_setup"] += 1
            continue
        seen.add(d.signal_uid)
        if d.rejection_reason:
            reasons["rejected: " + d.rejection_reason.split(":")[0]] += 1
            results.append((d, "rejected", None))
            continue
        reasons["confirmed"] += 1
        results.append((d, *outcome(d, m5_all)))

    if verbose:
        print(f"{bs.symbol} account {account.id}: {len(steps)} M5 bars "
              f"{steps[0]:%Y-%m-%d %H:%M} .. {steps[-1]:%Y-%m-%d %H:%M} UTC")
        for reason, n in reasons.most_common():
            print(f"  {n:5}  {reason}")
        for d, res, r in results:
            print(f"  {d.trigger_bar_time:%m-%d %H:%M} {d.direction.value:4} {d.setup_type:15} "
                  f"entry {d.entry_price} SL {d.stop_loss} TP {d.take_profit} "
                  f"RR {d.risk_reward} score {d.score} -> {res}"
                  + (f" ({r:+.1f}R)" if r is not None else "")
                  + (f" [{d.rejection_reason}]" if d.rejection_reason else ""))
        closed = [r for _, res, r in results if r is not None]
        if closed:
            print(f"  closed: {len(closed)}, wins {sum(r > 0 for r in closed)}, "
                  f"total {sum(closed):+.1f}R (rough, see module docstring)")
    return reasons, results


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--account", type=int, required=True)
    p.add_argument("--instrument", required=True, choices=[c.value for c in CanonicalInstrument])
    p.add_argument("--days", type=float, default=3)
    args = p.parse_args(argv)

    from app.db.session import SessionLocal

    with SessionLocal() as db:
        row = db.execute(select(BrokerSymbol, TradingAccount).join(TradingAccount)
                         .join(Instrument).where(BrokerSymbol.account_id == args.account,
                                                 Instrument.code == args.instrument)).first()
        if row is None:
            print("no such account/instrument mapping")
            return 2
        replay(db, row[0], row[1], args.days)
    return 0


if __name__ == "__main__":
    sys.exit(main())
