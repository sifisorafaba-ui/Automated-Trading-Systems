"""Demo-account smoke test of the full order path on a real MT5 terminal.

    python -m app.execution.smoke --broker EXNESS --instrument XAUUSD          # plan only
    python -m app.execution.smoke --broker EXNESS --instrument XAUUSD --yes    # place it

Places the broker's MINIMUM volume as a BUY with a stop 1 x H1 ATR below and a target 2R
above, then: verifies the broker-side stop on the live position, tightens the stop once and
verifies it again, closes the position, and prints the deals and P/L. Refuses to run on
anything but a demo account. Uses its own magic number so the trade monitor ignores it; no
trade rows are created, every step is written to the audit log.
"""

import argparse
import sys
import time
from decimal import Decimal

from sqlalchemy import select

from app.brokers.interfaces import OrderRequest
from app.domain import AuditCategory, CanonicalInstrument, Direction, Severity, Timeframe
from app.execution.protection import point
from app.services.reporting import audit

SMOKE_MAGIC_OFFSET = 9


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--broker", required=True, choices=["RCG", "EXNESS"])
    p.add_argument("--instrument", required=True, choices=[c.value for c in CanonicalInstrument])
    p.add_argument("--yes", action="store_true", help="actually place the demo order")
    args = p.parse_args(argv)

    import MetaTrader5 as mt5

    from app.brokers.mt5_adapter import MT5Adapter, TerminalNotRunning
    from app.core.config import get_settings
    from app.db.session import SessionLocal
    from app.models import BrokerSymbol, Instrument, MarketAnalysis, TradingAccount

    s = get_settings()
    a = MT5Adapter(mt5, s.terminal_path(args.broker), s.mt5_connect_timeout_ms,
                   auto_launch=s.mt5_auto_launch)
    try:
        snap = a.connect()
    except TerminalNotRunning as exc:
        print(exc)
        return 2
    if not snap.is_demo:
        print(f"REFUSED: {snap.login} is not a demo account.")
        return 2
    if not snap.trade_allowed:
        from app.risk.engine import ALGO_OFF
        print(f"Cannot trade: {ALGO_OFF}. Turn it on in this terminal and run again.")
        return 2
    magic = s.magic_number + SMOKE_MAGIC_OFFSET
    with SessionLocal() as db:
        acc = db.scalar(select(TradingAccount).where(TradingAccount.login == snap.login))
        bs = db.scalar(select(BrokerSymbol).join(Instrument).where(
            BrokerSymbol.account_id == acc.id, Instrument.code == args.instrument))
        atr = db.scalar(select(MarketAnalysis.atr14).where(
            MarketAnalysis.broker_symbol_id == bs.id, MarketAnalysis.timeframe == Timeframe.H1)
            .order_by(MarketAnalysis.as_of.desc()).limit(1))
        spec = a.symbol_spec(bs.symbol)
        q = a.quote(bs.symbol)
        pt = point(spec.digits)
        stop = (q.ask - Decimal(atr)).quantize(pt)
        target = (q.ask + 2 * Decimal(atr)).quantize(pt)
        vol = spec.volume_min
        loss = -a.calc_profit(bs.symbol, Direction.BUY, vol, q.ask, stop)
        print(f"{args.broker} demo {snap.login}: BUY {vol} {bs.symbol} at ~{q.ask}, stop {stop}, "
              f"target {target}. Loss at stop ~{loss:.2f} {snap.currency} "
              f"({loss / snap.equity * 100:.3f}% of equity).")
        if loss <= 0:
            print("The terminal reports no loss at the stop: it is still syncing after start-up."
                  " Wait a minute and run again.")
            return 2
        if any(pos.magic_number == magic for pos in a.positions()):
            print("A smoke-test position is already open; close it first.")
            return 2
        if not args.yes:
            print("Plan only. Add --yes to place this demo order.")
            return 0

        def log(action, msg, sev=Severity.INFO):
            print(" ", msg)
            audit(db, AuditCategory.EXECUTION, "smoke", action, msg, sev, account_id=acc.id)
            db.commit()

        req = OrderRequest(bs.symbol, Direction.BUY, vol, q.ask, stop, target,
                           max(10, 3 * int((q.ask - q.bid) / pt)), magic, "ats:smoke")
        chk = a.check_order(req)
        log("smoke_check", f"pre-check: retcode {chk.retcode} {chk.comment}")
        if not chk.accepted:
            return 1
        res = a.send_order(req)
        log("smoke_send", f"send: retcode {res.retcode} {res.comment}, order {res.order_ticket}, "
                          f"price {res.fill_price}")
        if not res.accepted:
            return 1
        pos = None
        for _ in range(10):
            pos = a.find_position(bs.symbol, res.order_ticket, "ats:smoke")
            if pos:
                break
            time.sleep(0.5)
        if pos is None:
            log("smoke_no_position", "NO POSITION FOUND - check the terminal now",
                Severity.CRITICAL)
            return 1
        ok = pos.stop_loss is not None and abs(pos.stop_loss - stop) <= 2 * pt
        log("smoke_verify", f"position {pos.ticket}: fill {pos.open_price}, broker stop "
                            f"{pos.stop_loss} -> {'VERIFIED' if ok else 'MISSING/WRONG'}",
            Severity.INFO if ok else Severity.CRITICAL)
        tighter = (stop + Decimal(atr) / 4).quantize(pt)
        mod = a.modify_protection(pos.ticket, tighter, target)
        after = a.position(pos.ticket)
        log("smoke_modify", f"tighten stop to {tighter}: retcode {mod.retcode} {mod.comment}; "
                            f"broker now shows {after.stop_loss if after else 'no position'}")
        close = a.close_position(pos.ticket, magic_number=magic, comment="ats:smoke:close")
        log("smoke_close", f"close: retcode {close.retcode} {close.comment}, "
                           f"price {close.fill_price}")
        time.sleep(1)
        deals = a.position_deals(pos.ticket)
        pnl = sum((d.profit + d.commission + d.swap for d in deals), Decimal(0))
        still_open = a.position(pos.ticket) is not None
        log("smoke_result", f"{len(deals)} deals, P/L {pnl} {snap.currency}; position "
                            f"{'STILL OPEN - close it manually' if still_open else 'closed'}",
            Severity.CRITICAL if still_open else Severity.INFO)
        return 0 if ok and not still_open else 1


if __name__ == "__main__":
    sys.exit(main())
