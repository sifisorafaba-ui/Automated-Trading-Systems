"""Backtest and validate the strategy on one account's stored history.

    python -m app.backtest.run --account 3
    python -m app.backtest.run --account 3 --commission 0 --split 0.7 --folds 4

1. Stage A (app/backtest/signals.py): signals for every variant, in one pass per instrument.
2. Stage B (app/backtest/simulator.py): each variant traded on a simulated copy of the account.
3. Validation: in-sample = the first `--split` of the period, out-of-sample = the rest; the
   variant chosen is the one with the best IN-SAMPLE expectancy (min 30 trades), and its
   OUT-OF-SAMPLE result is what counts. Walk-forward folds show whether results are stable.
4. Report folder reports/backtest-acc<id>-<time>/: summary.md, results.json, trades CSV per
   variant, equity curve CSV.
"""

import argparse
import csv
import json
import sys
from dataclasses import asdict
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path

import pandas as pd
from sqlalchemy import select

from app.analysis.indicators import atr
from app.analysis.service import engine_from_db
from app.backtest import metrics
from app.backtest.signals import generate
from app.backtest.simulator import Costs, Management, RiskRules, SymbolSpec, simulate
from app.domain import Timeframe
from app.market_data.servertime import rule_for
from app.market_data.service import TF_SECONDS, load_frame
from app.models import BrokerSymbol, Instrument, StrategySetting, TradingAccount
from app.risk.engine import active_limits
from app.strategies.interfaces import SymbolContext
from app.strategies.mtf_price_action import NAME

VARIANTS = {
    "baseline": {},
    "h4_h1_alignment": {"htf_alignment": "h4_h1"},
    "rr_2_only": {"risk_reward_targets": [2.0]},
    "wider_stops": {"atr_stop_buffer_mult": 0.5, "min_stop_atr_m15": 1.0},
    "bos_retest_only": {"setup_types": ["bos_retest"]},
    "zone_rejection_only": {"setup_types": ["zone_rejection"]},
}
MIN_IS_TRADES = 30


def usd_rate(siblings: list[BrokerSymbol]) -> float | None:
    """Account currency per 1 USD, implied by any USD-profit symbol with a sane tick value."""
    for s in siblings:
        raw = s.raw_spec or {}
        if raw.get("currency_profit") == "USD" and float(s.tick_value or 0) > 0:
            return float(s.tick_value) / (float(s.tick_size) * float(s.contract_size or 1))
    return None


def spec_from(bs: BrokerSymbol, instrument: str,
              siblings: list[BrokerSymbol] | None = None, warn=print) -> SymbolSpec:
    raw = bs.raw_spec or {}
    r3 = raw.get("swap_rollover3days", 3)
    tick_value = float(bs.tick_value or 0)
    if tick_value <= 0:
        # A terminal that has just started can report tick value 0; derive it instead.
        rate = usd_rate(siblings or []) if raw.get("currency_profit") == "USD" else None
        if rate is None:
            raise ValueError(f"{bs.symbol}: tick value 0 and no USD rate to derive it from")
        tick_value = rate * float(bs.tick_size) * float(bs.contract_size or 1)
        warn(f"{bs.symbol}: stored tick value is 0; using {tick_value:.6f} derived from "
             f"the USD rate {rate:.4f} of the broker's other symbols")
    return SymbolSpec(
        symbol=bs.symbol, instrument=instrument, digits=bs.digits or 2,
        tick_size=float(bs.tick_size), tick_value=tick_value,
        contract_size=float(bs.contract_size or 1), volume_min=float(bs.volume_min),
        volume_step=float(bs.volume_step), volume_max=float(bs.volume_max),
        swap_mode=int(raw.get("swap_mode", 0) or 0), swap_long=float(raw.get("swap_long", 0) or 0),
        swap_short=float(raw.get("swap_short", 0) or 0), rollover3=(int(r3) - 1) % 7)


def run(db, account_id: int, split: float = 0.7, folds: int = 4,
        commission: float | None = None, variants: dict | None = None,
        start_equity: float | None = None, use_cache: bool = True, log=print) -> dict:
    variants = variants or VARIANTS
    acc = db.get(TradingAccount, account_id)
    rule, offset = rule_for(acc.broker), acc.server_utc_offset_min or 0
    strat_row = db.scalar(select(StrategySetting).where(StrategySetting.name == NAME)
                      .order_by(StrategySetting.version.desc()))
    base_params = dict(strat_row.parameters or {}) if strat_row else {}
    tm = (strat_row.trade_management if strat_row else None) or {}
    engine = engine_from_db(db)
    lim = active_limits(db, acc.id)
    rules = RiskRules(
        risk_pct=float(lim.risk_per_trade_pct), max_open=lim.max_open_trades,
        max_per_instrument=lim.max_trades_per_instrument,
        max_consecutive_losses=lim.max_consecutive_losses,
        max_daily_loss_pct=float(lim.max_daily_loss_pct),
        max_open_risk_pct=float(lim.max_combined_open_risk_pct or 2),
        min_rr=float(lim.min_risk_reward)) if lim else RiskRules()
    comm = commission if commission is not None else float(
        (acc.broker.adapter_config or {}).get("commission_per_lot", 0))
    costs = Costs(commission_per_lot=comm)
    mgmt = Management(
        break_even=bool((tm.get("break_even") or {}).get("enabled")),
        be_trigger_r=float((tm.get("break_even") or {}).get("trigger_r", 1.0)),
        be_offset_points=float((tm.get("break_even") or {}).get("offset_points", 0)),
        trailing=bool((tm.get("trailing_stop") or {}).get("enabled")),
        trail_atr_mult=float((tm.get("trailing_stop") or {}).get("atr_mult", 1.5)))

    rows = db.execute(select(BrokerSymbol, Instrument.code).join(Instrument)
                      .where(BrokerSymbol.account_id == acc.id)).all()
    specs, bars, atrs, all_signals, reasons = {}, {}, {}, [], {}
    period_start = period_end = None
    for bs, code in rows:
        full = {tf: load_frame(db, bs.id, tf) for tf in Timeframe}
        m5 = full[Timeframe.M5]
        if len(m5) < 500:
            log(f"{bs.symbol}: not enough M5 history ({len(m5)} bars), skipped")
            continue
        specs[bs.symbol] = spec_from(bs, code.value, [r[0] for r in rows], log)
        bars[bs.symbol] = m5
        m15 = full[Timeframe.M15]
        a = atr(m15, 14)
        a.index = a.index + pd.Timedelta(seconds=TF_SECONDS[Timeframe.M15])   # known at close
        atrs[bs.symbol] = a
        start, end = m5.index[0], m5.index[-1] + pd.Timedelta(minutes=5)
        # Each instrument is replayed over its own history; the account covers the union.
        period_start = min(period_start, start) if period_start is not None else start
        period_end = max(period_end, end) if period_end is not None else end
        ctx = SymbolContext(bs.symbol, bs.digits or 2, bs.stops_level_points or 0,
                            server_offset_min=offset, dst_rule=rule,
                            **({"min_risk_reward": lim.min_risk_reward} if lim else {}))
        log(f"{bs.symbol}: Stage A over {len(m5)} M5 bars "
            f"({start:%Y-%m-%d} .. {end:%Y-%m-%d}), {len(variants)} variants...")
        sigs, why = generate(full, ctx, {k: {**base_params, **v} for k, v in variants.items()},
                             start, end, offset, rule, engine, use_cache,
                             progress=lambda n, total, t, s=bs.symbol: log(
                                 f"   {s} {n}/{total} {t:%Y-%m-%d}"))
        all_signals += sigs
        reasons[bs.symbol] = {k: dict(v) for k, v in why.items()}

    if not specs:
        raise SystemExit("no instrument has enough history")
    eq0 = start_equity or float(acc.last_equity)
    split_at = period_start + (period_end - period_start) * split
    fold_edges = [period_start + (period_end - period_start) * i / folds for i in range(folds + 1)]
    results = {}
    for name in variants:
        sigs = [s for s in all_signals if s.variant == name]
        sim = simulate(sigs, bars, specs, eq0, costs, rules, mgmt, atrs, offset, rule)
        ts = sim.trades
        is_t = [t for t in ts if pd.Timestamp(t.entry_time) < split_at]
        oos_t = [t for t in ts if pd.Timestamp(t.entry_time) >= split_at]
        results[name] = {
            "all": metrics.stats(ts, sim.equity, eq0),
            "in_sample": metrics.stats(is_t),
            "out_of_sample": metrics.stats(oos_t),
            "folds": [metrics.stats([t for t in ts if a <= pd.Timestamp(t.entry_time) < b])
                      for a, b in pairwise(fold_edges)],
            "by_instrument": metrics.breakdown(ts, lambda t: t.instrument),
            "by_setup": metrics.breakdown(ts, lambda t: t.setup_type),
            "by_direction": metrics.breakdown(ts, lambda t: t.direction),
            "by_exit": metrics.breakdown(ts, lambda t: t.reason),
            "signals": sum(1 for s in sigs if s.rejection is None),
            "rejected_in_sim": dict(sim.rejected), "warnings": sim.warnings,
            "_trades": ts, "_equity": sim.equity,
        }
    eligible = {k: v for k, v in results.items() if v["in_sample"]["trades"] >= MIN_IS_TRADES}
    pick_from = eligible or results
    chosen = max(pick_from, key=lambda k: (pick_from[k]["in_sample"]["expectancy_r"] or -99))
    return {"account": {"id": acc.id, "broker": acc.broker.code.value, "login": acc.login,
                        "currency": acc.currency},
            "period": [period_start.isoformat(), period_end.isoformat()],
            "split_at": split_at.isoformat(), "folds": [e.isoformat() for e in fold_edges],
            "start_equity": eq0, "costs": asdict(costs), "rules": asdict(rules),
            "management": asdict(mgmt), "variants": variants, "chosen": chosen,
            "chosen_on_enough_trades": bool(eligible), "reasons": reasons,
            "results": results}


def _fmt(s: dict, keys=("trades", "win_rate", "expectancy_r", "expectancy_r_ci95",
                        "profit_factor", "total_r", "net_pl", "max_drawdown_pct")) -> list:
    out = []
    for k in keys:
        v = s.get(k)
        if k == "win_rate" and v is not None:
            v = f"{v * 100:.0f}%"
        out.append("–" if v is None else str(v))
    return out


def write_report(rep: dict, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    res = rep["results"]
    a = rep["account"]
    lines = [f"# Backtest: {a['broker']} {a['login']} ({a['currency']})", "",
             f"Period {rep['period'][0][:10]} to {rep['period'][1][:10]}; in-sample until "
             f"{rep['split_at'][:10]}, out-of-sample after. "
             f"Start equity {rep['start_equity']:,.2f}.",
             f"Costs: {rep['costs']}. Management: {rep['management']}.", "",
             "## Variants", "",
             "| Variant | Trades | Win rate | Expectancy R | 95% CI | Profit factor | Total R | "
             "Net P/L | Max DD % |", "|" + "---|" * 9]
    for name, r in res.items():
        lines.append("| " + " | ".join([name] + _fmt(r["all"])) + " |")
    ch = rep["chosen"]
    lines += ["", f"## Chosen on in-sample: `{ch}`"
              + ("" if rep["chosen_on_enough_trades"] else
                 f" (no variant had {MIN_IS_TRADES}+ in-sample trades)"), "",
              "| Segment | Trades | Win rate | Expectancy R | 95% CI | Profit factor | Total R | "
              "Net P/L |", "|" + "---|" * 8]
    for seg in ("in_sample", "out_of_sample"):
        lines.append("| " + " | ".join([seg] + _fmt(res[ch][seg], keys=(
            "trades", "win_rate", "expectancy_r", "expectancy_r_ci95", "profit_factor",
            "total_r", "net_pl"))) + " |")
    lines += ["", f"**Out-of-sample verdict:** {metrics.verdict(res[ch]['out_of_sample'])}", "",
              "### Walk-forward folds (chosen variant)", "",
              "| Fold | Trades | Expectancy R | Total R | Net P/L |", "|---|---|---|---|---|"]
    for i, f in enumerate(res[ch]["folds"]):
        lines.append(f"| {i + 1} | {f['trades']} | {f['expectancy_r']} | {f['total_r']} | "
                     f"{f['net_pl']} |")
    for title, key in (("By instrument", "by_instrument"), ("By setup", "by_setup"),
                       ("By direction", "by_direction"), ("By exit", "by_exit")):
        lines += ["", f"### {title} (chosen variant)", "",
                  "| | Trades | Win rate | Expectancy R | 95% CI | Profit factor | Total R | "
                  "Net P/L |", "|" + "---|" * 8]
        for k, s in res[ch][key].items():
            lines.append("| " + " | ".join([k] + _fmt(s, keys=(
                "trades", "win_rate", "expectancy_r", "expectancy_r_ci95", "profit_factor",
                "total_r", "net_pl"))) + " |")
    lines += ["", "### Signals filtered in the simulation (chosen variant)", "",
              *[f"- {k}: {v}" for k, v in res[ch]["rejected_in_sim"].items()],
              *[f"- warning: {w}" for w in res[ch]["warnings"]]]
    (out_dir / "summary.md").write_text("\n".join(lines), encoding="utf-8")

    for name, r in res.items():
        with open(out_dir / f"trades-{name}.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            fields = list(asdict(r["_trades"][0]).keys()) if r["_trades"] else ["none"]
            w.writerow(fields)
            for t in r["_trades"]:
                w.writerow(asdict(t).values())
    eq = res[ch]["_equity"]
    eq.resample("1h").last().dropna().to_csv(out_dir / f"equity-{ch}.csv", header=["equity"])
    clean = {**rep, "results": {k: {kk: vv for kk, vv in v.items() if not kk.startswith("_")}
                                for k, v in res.items()}}
    (out_dir / "results.json").write_text(json.dumps(clean, indent=2, default=str),
                                          encoding="utf-8")
    return out_dir / "summary.md"


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--account", type=int, required=True)
    p.add_argument("--split", type=float, default=0.7)
    p.add_argument("--folds", type=int, default=4)
    p.add_argument("--commission", type=float, default=None,
                   help="round-trip commission per lot in account currency")
    p.add_argument("--equity", type=float, default=None)
    p.add_argument("--variants", default=None, help="comma list, default all")
    p.add_argument("--no-cache", action="store_true")
    args = p.parse_args(argv)
    from app.db.session import SessionLocal

    chosen = None
    if args.variants:
        chosen = {k: VARIANTS[k] for k in args.variants.split(",")}
    with SessionLocal() as db:
        rep = run(db, args.account, args.split, args.folds, args.commission, chosen,
                  args.equity, not args.no_cache)
    out = Path("reports") / f"backtest-acc{args.account}-{datetime.now(UTC):%Y%m%d-%H%M}"
    path = write_report(rep, out)
    print(path.read_text(encoding="utf-8"))
    print(f"\nReport: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
