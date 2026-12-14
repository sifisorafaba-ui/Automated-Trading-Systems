"""Download older history for backtesting (read-only; the terminal must be open).

    python -m app.backtest.history --broker EXNESS --months 12
    python -m app.backtest.history --broker RCG --months 12

Walks back month by month from the oldest stored bar of each symbol/timeframe until the target
date or until the broker has nothing older. Bars go through the same validation and server-time
-> UTC conversion as live data; existing bars are skipped. Safe to run while the workers run.

Targets (bars needed before the test period for the analysis to warm up are included):
  M5 and M15: `--months`; H1: + 3 months; H4: + 12 months; D1: + 72 months.
The terminal's Tools > Options > Charts > "Max bars in chart" caps how far back MT5 keeps
history; raise it (e.g. to Unlimited) if a timeframe stops early.
"""

import argparse
import sys
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from app.domain import Timeframe

EXTRA_MONTHS = {Timeframe.M5: 0, Timeframe.M15: 0, Timeframe.H1: 3, Timeframe.H4: 12,
                Timeframe.D1: 72}


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--broker", required=True, choices=["RCG", "EXNESS"])
    p.add_argument("--months", type=int, default=12)
    args = p.parse_args(argv)

    import MetaTrader5 as mt5

    from app.brokers.mt5_adapter import MT5Adapter, TerminalNotRunning
    from app.brokers.worker import _insert_bars
    from app.core.config import get_settings
    from app.db.session import SessionLocal
    from app.market_data.servertime import offset_at, rule_for
    from app.models import BrokerSymbol, Candle, TradingAccount

    s = get_settings()
    a = MT5Adapter(mt5, s.terminal_path(args.broker), s.mt5_connect_timeout_ms,
                   auto_launch=s.mt5_auto_launch)
    try:
        snap = a.connect()
    except TerminalNotRunning as exc:
        print(exc)
        return 2
    now = datetime.now(UTC)
    with SessionLocal() as db:
        acc = db.scalar(select(TradingAccount).where(TradingAccount.login == snap.login,
                                                     TradingAccount.server == snap.server))
        rule, std = rule_for(acc.broker), acc.server_utc_offset_min or 0
        for bs in db.scalars(select(BrokerSymbol).where(BrokerSymbol.account_id == acc.id)):
            for tf in Timeframe:
                target = now - timedelta(days=31 * (args.months + EXTRA_MONTHS[tf]))
                oldest = db.scalar(select(func.min(Candle.open_time)).where(
                    Candle.broker_symbol_id == bs.id, Candle.timeframe == tf))
                end = (oldest if oldest.tzinfo else oldest.replace(tzinfo=UTC)) if oldest else now
                added, empty_runs = 0, 0
                while end > target and empty_runs < 2:
                    start = max(target, end - timedelta(days=31))
                    srv = lambda t: t + timedelta(minutes=offset_at(std, rule, t))  # noqa: E731
                    try:
                        bars = a.bars_range(bs.symbol, tf, srv(start), srv(end), std, rule)
                    except Exception as exc:
                        print(f"  {bs.symbol} {tf.value}: {exc}")
                        break
                    bars = [b for b in bars if b.open_time < end]
                    n, rejected = _insert_bars(db, bs.id, tf, bars, None, std, rule, now)
                    db.commit()
                    added += n
                    empty_runs = empty_runs + 1 if not bars else 0
                    end = start
                first = db.scalar(select(func.min(Candle.open_time)).where(
                    Candle.broker_symbol_id == bs.id, Candle.timeframe == tf))
                total = db.scalar(select(func.count()).select_from(Candle).where(
                    Candle.broker_symbol_id == bs.id, Candle.timeframe == tf))
                print(f"{bs.symbol:8} {tf.value:4} +{added:6} bars -> {total:6} total, "
                      f"from {first:%Y-%m-%d}")
    a.disconnect()
    return 0


if __name__ == "__main__":
    sys.exit(main())
