"""Demo forward test: how the live demo system actually behaves, measured against the backtest.

`python -m app.validation.forward --account 3 [--since 2026-12-11] [--no-parity]`
`python -m app.validation.forward --start "reason"` marks the beginning of a test: do it once,
on the computer the bot will stay on. Everything is measured from the newest mark.

The report covers five things:

* Results: closed demo trades in R with the same statistics (and 95% interval) as the backtest,
  and whether that is consistent with the backtest's own interval.
* Execution quality: fill slippage, how quickly every stop was confirmed by the broker, partial
  fills, rejections, emergency closes, positions left unprotected, risk taken per trade.
* Signal funnel: confirmed / rejected (by reason) / executed / expired signals.
* Continuity: the share of open-market time the worker was running, and operator actions or
  settings changes that interrupted the test.
* Parity: the Stage A replay is run over the same period on the stored bars and compared with
  the signals the live worker produced. Live-only or replay-only signals point at differences
  between live and test conditions (late or revised bars, worker downtime, a bug) and are
  listed one by one. Replay-only signals at times the worker was offline are counted apart.
"""

import argparse
import json
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from pathlib import Path

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.backtest import metrics
from app.backtest.simulator import TradeResult
from app.domain import (
    AuditCategory,
    Severity,
    SignalStatus,
    Timeframe,
    TradeEventType,
    TradeStatus,
)
from app.models import (
    AccountSnapshot,
    AuditEvent,
    BrokerSymbol,
    Instrument,
    StrategySetting,
    Trade,
    TradeEvent,
    TradingAccount,
    TradingSignal,
)
from app.services.alerts import markets_open
from app.strategies.mtf_price_action import NAME, RULES_VERSION

REPORTS = Path("reports")
OFFLINE_GAP = timedelta(minutes=15)       # no heartbeat this close to a bar = worker offline
BEAT_GAP = timedelta(minutes=2)           # a longer silence is time the worker was not running
START = "forward_test_started"
INTERRUPTIONS = ("emergency_stop", "close_all_requested", "auto_trading_disabled",
                 "auto_trading_enabled", "strategy_trading_off", "strategy_trading_on",
                 "account_trading_off", "symbol_trading_off", "risk_limits_changed",
                 "risk_limits_approved")


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _f(v) -> float | None:
    return float(v) if v is not None else None


def start_test(db: Session, note: str, actor: str = "cli") -> datetime:
    """Mark the start of a forward test, with the versions it is about."""
    from app.risk.engine import active_limits
    from app.services.reporting import audit
    s = db.scalar(select(StrategySetting).where(StrategySetting.name == NAME)
                  .order_by(StrategySetting.version.desc()))
    lim, now = active_limits(db), datetime.now(UTC)
    ev = audit(db, AuditCategory.CONTROL, "validation", START, f"Forward test started: {note}",
               Severity.WARNING, actor=actor, strategy=NAME, rules_version=RULES_VERSION,
               settings_version=s.version if s else None,
               limits_version=lim.version if lim else None)
    ev.occurred_at = now
    db.commit()
    return now


def go_live_time(db: Session) -> datetime | None:
    """Start of the forward test: the newest mark, else when automated demo trading was first
    switched on."""
    marked = db.scalar(select(AuditEvent.occurred_at).where(AuditEvent.action == START)
                       .order_by(AuditEvent.occurred_at.desc()))
    return marked or db.scalar(select(AuditEvent.occurred_at)
                     .where(AuditEvent.action == "auto_trading_enabled")
                     .order_by(AuditEvent.occurred_at))


# ---- results ------------------------------------------------------------------------------
def closed_trades(db: Session, account_id: int, since: datetime) -> list[TradeResult]:
    rows = db.execute(
        select(Trade, Instrument.code, BrokerSymbol.symbol, TradingSignal.setup_type)
        .join(Instrument, Trade.instrument_id == Instrument.id)
        .join(BrokerSymbol, Trade.broker_symbol_id == BrokerSymbol.id)
        .outerjoin(TradingSignal, Trade.signal_id == TradingSignal.id)
        .where(Trade.account_id == account_id, Trade.status == TradeStatus.CLOSED,
               Trade.opened_at >= since)
        .order_by(Trade.closed_at)).all()
    out = []
    for t, code, sym, setup in rows:
        net = float(t.realized_pnl or 0)
        risk = float(t.planned_risk_amount or 0)
        r = _f(t.r_multiple) if t.r_multiple is not None else (net / risk if risk else 0.0)
        hold = ((t.closed_at - t.opened_at).total_seconds() / 60
                if t.closed_at and t.opened_at else 0.0)
        comm, swap = float(t.commission or 0), float(t.swap or 0)
        out.append(TradeResult(
            "live", sym, getattr(code, "value", str(code)), t.direction.value, setup or "?",
            "", str(t.opened_at), str(t.closed_at), float(t.fill_price or t.requested_price),
            float(t.close_price or 0), float(t.initial_stop_loss), _f(t.take_profit),
            float(t.volume), t.close_reason or "?", net - swap + comm, comm, swap, net, risk,
            r, hold))
    return out


def backtest_reference(account_id: int, reports: Path = REPORTS) -> dict | None:
    """Baseline statistics from the latest backtest of this account, if one exists."""
    runs = sorted(reports.glob(f"backtest-acc{account_id}-*/results.json"))
    if not runs:
        return None
    data = json.loads(runs[-1].read_text(encoding="utf-8"))
    base = data["results"].get("baseline") or next(iter(data["results"].values()))
    return {"report": str(runs[-1].parent), "period": data.get("period"),
            "stats": base["all"]}


def consistency(live: dict, ref: dict | None) -> str:
    """Is the live expectancy plausible given the backtest? Cautious on purpose."""
    if not ref:
        return "No backtest of this account to compare with."
    n, exp = live["trades"], live["expectancy_r"]
    b_exp, b_ci = ref["stats"]["expectancy_r"], ref["stats"].get("expectancy_r_ci95")
    if n < 20:
        return (f"{n} closed demo trades so far: too few to compare with the backtest "
                f"(backtest expectancy {b_exp}R). Keep collecting.")
    lo, hi = live.get("expectancy_r_ci95") or (None, None)
    if lo is not None and b_exp is not None and not (lo <= b_exp <= hi):
        side = "below" if hi < b_exp else "above"
        return (f"Live expectancy {exp}R with interval ({lo}, {hi}) is {side} the backtest's "
                f"{b_exp}R: live conditions differ from the test. Investigate before relying "
                "on the backtest.")
    msg = f"Live expectancy {exp}R is consistent with the backtest ({b_exp}R"
    msg += f", interval {tuple(b_ci)})." if b_ci else ")."
    return msg


# ---- execution quality ---------------------------------------------------------------------
def execution_quality(db: Session, account_id: int, since: datetime, limit_pct: float | None
                      ) -> dict:
    trades = db.scalars(select(Trade).where(Trade.account_id == account_id,
                                            Trade.created_at >= since)).all()
    ids = [t.id for t in trades]
    events = Counter(db.scalars(select(TradeEvent.event_type)
                                .where(TradeEvent.trade_id.in_(ids))).all()) if ids else Counter()
    opened = [t for t in trades if t.opened_at is not None]
    slips, lat = [], []
    pts = {bs.id: 10 ** -(bs.digits or 2) for bs in db.scalars(
        select(BrokerSymbol).where(BrokerSymbol.account_id == account_id))}
    for t in opened:
        if t.fill_price is not None and t.requested_price is not None:
            adverse = (t.fill_price - t.requested_price if t.direction.value == "BUY"
                       else t.requested_price - t.fill_price)
            slips.append(float(adverse) / pts.get(t.broker_symbol_id, 0.01))
        if t.stop_verified_at is not None:
            lat.append((t.stop_verified_at - t.opened_at).total_seconds())
    unverified = [t.id for t in opened if t.stop_verified_at is None]
    risks = [float(t.planned_risk_pct) for t in trades if t.planned_risk_pct is not None]
    tickets = Counter(t.broker_position_ticket for t in trades if t.broker_position_ticket)
    return {
        "orders": len(trades), "opened": len(opened),
        "status": dict(Counter(t.status.value for t in trades)),
        "stops_confirmed": len(opened) - len(unverified), "stops_unconfirmed_trade_ids": unverified,
        "stop_confirm_seconds_avg": round(sum(lat) / len(lat), 2) if lat else None,
        "stop_confirm_seconds_max": round(max(lat), 2) if lat else None,
        "slippage_points_avg": round(sum(slips) / len(slips), 1) if slips else None,
        "slippage_points_worst": round(max(slips), 1) if slips else None,
        "partial_fills": events[TradeEventType.PARTIAL_FILL],
        "broker_rejections": events[TradeEventType.ORDER_REJECTED],
        "stop_verification_failures": events[TradeEventType.STOP_VERIFICATION_FAILED],
        "emergency_closes": events[TradeEventType.EMERGENCY_CLOSE],
        "reconciled": events[TradeEventType.RECONCILED],
        "open_unprotected_now": sum(1 for t in trades if t.status == TradeStatus.UNPROTECTED),
        "risk_pct_max": round(max(risks), 3) if risks else None,
        "risk_limit_pct": limit_pct,
        "risk_over_limit_trade_ids": [t.id for t in trades if limit_pct is not None
                                      and t.planned_risk_pct is not None
                                      and float(t.planned_risk_pct) > limit_pct + 1e-6],
        "duplicate_position_tickets": [k for k, v in tickets.items() if v > 1],
    }


def signal_funnel(db: Session, account_id: int, since: datetime) -> dict:
    sigs = db.scalars(select(TradingSignal).where(TradingSignal.account_id == account_id,
                                                  TradingSignal.created_at >= since)).all()
    by_status = Counter(s.status.value for s in sigs)
    reasons = Counter((s.rejection_reason or "?").split(":")[0] for s in sigs
                      if s.status == SignalStatus.REJECTED)
    return {"signals": len(sigs), "by_status": dict(by_status),
            "rejection_reasons": dict(reasons.most_common(12))}


# ---- parity ---------------------------------------------------------------------------------
def heartbeat_times(db: Session, account_id: int, since: datetime) -> pd.DatetimeIndex:
    ts = db.scalars(select(AccountSnapshot.taken_at).where(AccountSnapshot.account_id == account_id,
                                                           AccountSnapshot.taken_at >= since)
                    .order_by(AccountSnapshot.taken_at)).all()
    return pd.DatetimeIndex(pd.to_datetime(ts, utc=True))


def was_online(beats: pd.DatetimeIndex, t: pd.Timestamp) -> bool:
    if beats.empty:
        return False
    i = beats.searchsorted(t)
    near = [beats[j] for j in (i - 1, i) if 0 <= j < len(beats)]
    return any(abs(b - t) <= OFFLINE_GAP for b in near)


def continuity(db: Session, account_id: int, since: datetime, until: datetime) -> dict:
    """How much of the open-market time this account's worker was running."""
    beats = [b.to_pydatetime() for b in heartbeat_times(db, account_id, since) if b <= until]
    online, gaps = set(), []
    edges = [since, *beats, until]
    for a, b in pairwise(edges):
        if b - a > BEAT_GAP:
            gaps.append((a, b))
    minute = since.replace(second=0, microsecond=0)
    opened = total_off = 0
    i = 0
    while minute < until:
        if markets_open(minute):
            opened += 1
            while i < len(gaps) and gaps[i][1] <= minute:
                i += 1
            if i < len(gaps) and gaps[i][0] <= minute < gaps[i][1]:
                total_off += 1
                online.add(i)
        minute += timedelta(minutes=1)
    longest = sorted((gaps[k] for k in online), key=lambda g: g[0] - g[1])[:5]
    acts = db.execute(select(AuditEvent.occurred_at, AuditEvent.action, AuditEvent.message).where(
        AuditEvent.action.in_(INTERRUPTIONS), AuditEvent.occurred_at > since,
        AuditEvent.occurred_at <= until).order_by(AuditEvent.occurred_at)).all()
    return {"market_hours": round(opened / 60, 1), "offline_hours": round(total_off / 60, 1),
            "coverage_pct": round(100 * (opened - total_off) / opened, 1) if opened else None,
            "gaps": len(online),
            "longest_gaps": [f"{a:%Y-%m-%d %H:%M} to {b:%Y-%m-%d %H:%M}" for a, b in longest],
            "operator_actions": [f"{t:%Y-%m-%d %H:%M} {a}: {m}" for t, a, m in acts]}


def compare_signals(live: list[dict], replay: list[dict], beats: pd.DatetimeIndex,
                    tick: dict[str, float]) -> dict:
    """Match live and replayed signals by uid; report differences and unmatched ones."""
    L = {s["uid"]: s for s in live}
    R = {s["uid"]: s for s in replay}
    matched, differ = [], []
    for uid in L.keys() & R.keys():
        a, b = L[uid], R[uid]
        tk = tick.get(a["symbol"], 0.01)
        d = {k: (a[k], b[k]) for k in ("direction", "entry", "stop", "target")
             if (a[k] != b[k] if k == "direction"
                 else (a[k] is None) != (b[k] is None)
                 or (a[k] is not None and abs(a[k] - b[k]) > tk * 1.5))}
        (differ if d else matched).append({"uid": uid, **({"diff": d} if d else {})})
    live_only = [L[u] for u in sorted(L.keys() - R.keys())]
    rep_only = [R[u] for u in sorted(R.keys() - L.keys())]
    offline = [s for s in rep_only if not was_online(beats, pd.Timestamp(s["time"]))]
    online = [s for s in rep_only if was_online(beats, pd.Timestamp(s["time"]))]
    comparable = len(matched) + len(differ) + len(live_only) + len(online)
    return {"matched": len(matched), "matched_with_differences": differ,
            "live_only": live_only, "replay_only_worker_online": online,
            "replay_only_worker_offline": len(offline),
            "agreement_pct": round(100 * len(matched) / comparable, 1) if comparable else None}


def parity(db: Session, account: TradingAccount, since: datetime, until: datetime,
           log=print) -> dict:
    from app.analysis.service import engine_from_db
    from app.backtest.signals import generate
    from app.market_data.servertime import rule_for
    from app.market_data.service import load_frame
    from app.risk.engine import active_limits
    from app.strategies.interfaces import SymbolContext

    rule, offset = rule_for(account.broker), account.server_utc_offset_min or 0
    strat = db.scalar(select(StrategySetting).where(StrategySetting.name == NAME)
                      .order_by(StrategySetting.version.desc()))
    params = dict(strat.parameters or {}) if strat else {}
    engine, lim = engine_from_db(db), active_limits(db, account.id)
    replay, tick = [], {}
    for bs in db.scalars(select(BrokerSymbol).where(BrokerSymbol.account_id == account.id)):
        full = {tf: load_frame(db, bs.id, tf) for tf in Timeframe}
        m5 = full[Timeframe.M5]
        m5 = m5[(m5.index >= pd.Timestamp(since)) & (m5.index < pd.Timestamp(until))]
        if m5.empty:
            continue
        tick[bs.symbol] = float(bs.tick_size or 0.01)
        ctx = SymbolContext(bs.symbol, bs.digits or 2, bs.stops_level_points or 0,
                            server_offset_min=offset, dst_rule=rule,
                            **({"min_risk_reward": lim.min_risk_reward} if lim else {}))
        log(f"{bs.symbol}: parity replay over {len(m5)} M5 bars...")
        sigs, _ = generate(full, ctx, {"live": params}, m5.index[0],
                           m5.index[-1] + pd.Timedelta(minutes=5), offset, rule, engine,
                           use_cache=False)
        replay += [{"uid": f"a{account.id}:{s.uid}", "symbol": s.symbol, "time": s.signal_time,
                    "direction": s.direction, "entry": s.entry, "stop": s.stop,
                    "target": s.target} for s in sigs if s.rejection is None]
    live_rows = db.execute(
        select(TradingSignal, BrokerSymbol.symbol).join(BrokerSymbol)
        .where(TradingSignal.account_id == account.id, TradingSignal.created_at >= since,
               TradingSignal.created_at < until,
               TradingSignal.status != SignalStatus.REJECTED)).all()
    live = [{"uid": s.signal_uid, "symbol": sym, "time": str(s.trigger_bar_time),
             "direction": s.direction.value, "entry": _f(s.entry_price), "stop": _f(s.stop_loss),
             "target": _f(s.take_profit)} for s, sym in live_rows]
    # Strategy-level rejections (e.g. R:R) are stored live but not emitted by the replay.
    return compare_signals(live, replay, heartbeat_times(db, account.id, since), tick)


# ---- report ---------------------------------------------------------------------------------
def report(db: Session, account_id: int, since: datetime | None = None,
           until: datetime | None = None, with_parity: bool = True, log=print) -> dict:
    from app.risk.engine import active_limits

    acc = db.get(TradingAccount, account_id)
    if acc is None:
        raise SystemExit(f"account {account_id} not found")
    since = since or go_live_time(db) or datetime.now(UTC) - timedelta(days=30)
    until = until or datetime.now(UTC)
    lim = active_limits(db, acc.id)
    trades = closed_trades(db, acc.id, since)
    live_stats = metrics.stats(trades)
    ref = backtest_reference(acc.id)
    out = {
        "account": {"id": acc.id, "broker": acc.broker.code.value, "login": acc.login,
                    "currency": acc.currency},
        "since": since.isoformat(), "until": until.isoformat(),
        "days": round((until - since).total_seconds() / 86400, 1),
        "results": live_stats,
        "by_instrument": metrics.breakdown(trades, lambda t: t.instrument),
        "backtest": ref, "consistency": consistency(live_stats, ref),
        "verdict": metrics.verdict(live_stats),
        "execution": execution_quality(db, acc.id, since,
                                       float(lim.risk_per_trade_pct) if lim else None),
        "signals": signal_funnel(db, acc.id, since),
    }
    if with_parity:
        out["continuity"] = continuity(db, acc.id, _aware(since), until)
        out["parity"] = parity(db, acc, since, until, log)
    return out


def write_report(rep: dict, out_dir: Path) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "results.json").write_text(json.dumps(rep, indent=2, default=str),
                                          encoding="utf-8")
    a, r, e = rep["account"], rep["results"], rep["execution"]
    lines = [
        f"# Forward test: {a['broker']} {a['login']} ({a['currency']})", "",
        f"{rep['since'][:16]} to {rep['until'][:16]} UTC ({rep['days']} days).", "",
        "## Results (closed demo trades)", "",
        f"Trades {r['trades']}, win rate {r['win_rate']}, expectancy {r['expectancy_r']}R "
        f"(95% interval {r['expectancy_r_ci95']}), total {r['total_r']}R, "
        f"net {r['net_pl']}.", "",
        f"**Verdict:** {rep['verdict']}", "",
        f"**Against the backtest:** {rep['consistency']}", "",
        "## Execution quality", "",
        "| Check | Value |", "|---|---|",
    ]
    for k, v in e.items():
        lines.append(f"| {k.replace('_', ' ')} | {v} |")
    if c := rep.get("continuity"):
        lines += ["", "## Continuity", "",
                  f"Running for {c['coverage_pct']}% of {c['market_hours']} open-market hours; "
                  f"{c['gaps']} gaps, {c['offline_hours']} h in total.", ""]
        lines += [f"- gap {g}" for g in c["longest_gaps"]]
        lines += [f"- {a}" for a in c["operator_actions"][:50]]
    s = rep["signals"]
    lines += ["", "## Signals", "", f"{s['signals']} stored: {s['by_status']}.", ""]
    if s["rejection_reasons"]:
        lines += ["Rejections: " + ", ".join(f"{k} {v}" for k, v in
                                             s["rejection_reasons"].items()), ""]
    if p := rep.get("parity"):
        lines += ["## Parity with the backtest replay", "",
                  f"Matched {p['matched']}, matched with differences "
                  f"{len(p['matched_with_differences'])}, live only {len(p['live_only'])}, "
                  f"replay only while the worker was online "
                  f"{len(p['replay_only_worker_online'])}, replay only while offline "
                  f"{p['replay_only_worker_offline']}. Agreement {p['agreement_pct']}%.", ""]
        for title, rows in (("Differences", p["matched_with_differences"]),
                            ("Live only", p["live_only"]),
                            ("Replay only (worker online)", p["replay_only_worker_online"])):
            if rows:
                lines += [f"### {title}", ""] + [f"- {json.dumps(x, default=str)}"
                                                 for x in rows[:50]] + [""]
    path = out_dir / "summary.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def main(argv=None) -> int:
    from app.db.session import SessionLocal

    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--account", type=int)
    ap.add_argument("--start", metavar="REASON", help="mark the start of a forward test")
    ap.add_argument("--since", help="UTC date/time; default: when automated trading went on")
    ap.add_argument("--no-parity", action="store_true", help="skip the Stage A replay")
    args = ap.parse_args(argv)
    since = (datetime.fromisoformat(args.since).replace(tzinfo=UTC) if args.since else None)
    if args.start:
        with SessionLocal() as db:
            print(f"Forward test starts at {start_test(db, args.start):%Y-%m-%d %H:%M} UTC")
        return 0
    if args.account is None:
        ap.error("--account is needed (or --start)")
    with SessionLocal() as db:
        rep = report(db, args.account, since, with_parity=not args.no_parity)
    out = REPORTS / f"forward-acc{args.account}-{datetime.now(UTC):%Y%m%d-%H%M}"
    path = write_report(rep, out)
    print(path.read_text(encoding="utf-8"))
    print(f"Report: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())


__all__ = ["report", "write_report", "compare_signals", "consistency", "Decimal"]
