"""Delete one account's stored bars and derived analysis so the worker re-downloads them.

    python -m app.market_data.rebuild --account 2          # dry run: shows what would go
    python -m app.market_data.rebuild --account 2 --yes    # do it

Use after a time-conversion fix (e.g. a broker's DST rule changed). Bars come back from the
broker on the worker's next cycle (it must be able to connect). Refuses if any trading signal
already references this account's analysis, because signals must keep their audit trail.
"""

import argparse
import sys

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.domain import AuditCategory, Severity
from app.models import (
    BrokerSymbol,
    Candle,
    MarketAnalysis,
    SupportResistanceZone,
    TradingAccount,
    TradingSignal,
)
from app.services.reporting import audit


def plan(db: Session, account_id: int) -> dict[str, int]:
    ids = select(BrokerSymbol.id).where(BrokerSymbol.account_id == account_id)
    count = lambda model, col: db.scalar(  # noqa: E731
        select(func.count()).select_from(model).where(col.in_(ids)))
    return {
        "market_data": count(Candle, Candle.broker_symbol_id),
        "market_analysis": count(MarketAnalysis, MarketAnalysis.broker_symbol_id),
        "support_resistance": count(SupportResistanceZone,
                                    SupportResistanceZone.broker_symbol_id),
        "trading_signals (blocks rebuild)": db.scalar(
            select(func.count()).select_from(TradingSignal)
            .where(TradingSignal.account_id == account_id)),
    }


def rebuild(db: Session, account_id: int, actor: str = "cli") -> dict[str, int]:
    counts = plan(db, account_id)
    if counts["trading_signals (blocks rebuild)"]:
        raise RuntimeError("account has trading signals; refusing to delete their inputs")
    ids = select(BrokerSymbol.id).where(BrokerSymbol.account_id == account_id)
    db.execute(delete(SupportResistanceZone).where(
        SupportResistanceZone.broker_symbol_id.in_(ids)))
    db.execute(delete(MarketAnalysis).where(MarketAnalysis.broker_symbol_id.in_(ids)))
    db.execute(delete(Candle).where(Candle.broker_symbol_id.in_(ids)))
    audit(db, AuditCategory.SYSTEM, "rebuild", "history_rebuild",
          f"Deleted stored bars/analysis for account {account_id} for re-download",
          Severity.WARNING, actor=actor, account_id=account_id, **{
              k.split(" ")[0]: v for k, v in counts.items()})
    db.commit()
    return counts


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--account", type=int, required=True)
    p.add_argument("--yes", action="store_true", help="actually delete")
    args = p.parse_args(argv)

    from app.db.session import SessionLocal

    with SessionLocal() as db:
        acc = db.get(TradingAccount, args.account)
        if acc is None:
            print(f"no account {args.account}")
            return 2
        counts = plan(db, acc.id)
        print(f"Account {acc.id}: {acc.label} ({acc.server})")
        for k, v in counts.items():
            print(f"  {k}: {v}")
        if not args.yes:
            print("Dry run. Re-run with --yes to delete; the worker then re-downloads.")
            return 0
        rebuild(db, acc.id)
        print("Deleted. Start the worker for this broker to re-download history.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
