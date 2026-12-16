"""Go-live readiness checklist: specification section 13.1, plus security and operations checks.

`python -m app.validation.readiness`  (exit code 0 only when every check passes)

Each check reports PASS, FAIL, PENDING (needs more time or evidence; nothing wrong) or WARN
(works, but should be fixed before live use), with the evidence behind it. Evidence comes from
the trading database, the latest backtest and forward-test reports, the automated test suite
and the local configuration.

Passing every check does NOT switch anything on. Live trading stays blocked by
LIVE_TRADING_ALLOWED / ALLOW_LIVE_ACCOUNT_CONNECTION, which only the operator can change, and
the system has no live-mode code path enabled in this phase.
"""

import json
import re
import sys
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.domain import AccountMode, TradeEventType, TradeStatus
from app.models import (
    AccountSnapshot,
    NewsEvent,
    RiskSetting,
    Trade,
    TradeEvent,
    TradingAccount,
    TradingSignal,
    User,
)
from app.strategies.registry import STRATEGIES
from app.validation.forward import execution_quality, go_live_time

ROOT = Path(__file__).resolve().parents[2]
FORWARD_MIN_DAYS = 56                 # eight weeks of demo trading ...
FORWARD_MIN_TRADES = 30               # ... and enough closed trades per account to judge
PARITY_MIN_PCT = 90.0
COVERAGE_MIN_PCT = 95.0               # of open-market time the worker was running
BACKUP_MAX_AGE = timedelta(hours=36)
HEARTBEAT_MAX_AGE = timedelta(minutes=5)

PASS, FAIL, PENDING, WARN = "PASS", "FAIL", "PENDING", "WARN"


@dataclass
class Check:
    id: str
    group: str
    title: str
    status: str
    evidence: list[str] = field(default_factory=list)


# Automated tests that demonstrate a criterion (file -> test names). Checked for presence here;
# `pytest` must pass for them to mean anything.
TESTS = {
    "isolation": {"test_worker.py": ["test_one_broker_failing_does_not_affect_the_other",
                                     "test_supervisor_restarts_crashed_worker_without_touching_the_other",
                                     "test_rcg_and_exness_accounts_never_retire_each_other"]},
    "orders": {"test_execution.py": ["test_broker_refusal_releases_risk",
                                     "test_timeout_is_reconciled_by_the_monitor",
                                     "test_missing_stop_is_reattached",
                                     "test_unprotectable_position_is_closed",
                                     "test_monitor_restores_a_removed_or_loosened_stop"]},
    "limits": {"test_risk_engine.py": ["test_daily_loss_limit", "test_drawdown_limit",
                                       "test_consecutive_losses_lockout"]},
    "restart": {"test_execution.py": ["test_position_seen_late_is_adopted",
                                      "test_timeout_is_reconciled_by_the_monitor"],
                "test_worker.py": ["test_later_cycles_add_only_new_bars"]},
    "duplicates": {"test_schema.py": ["test_duplicate_signal_uid_rejected"],
                   "test_execution.py": ["test_one_position_per_symbol"]},
    "once": {"test_execution_safety.py": [
        "test_timeout_after_a_real_fill_is_adopted_and_never_resent",
        "test_crash_while_sending_leaves_a_trade_the_monitor_resolves",
        "test_empty_position_list_does_not_close_an_open_trade",
        "test_database_refuses_a_second_trade_for_a_setup"],
        "test_postgres_concurrency.py": [
            "test_simultaneous_workers_never_exceed_the_combined_limits",
            "test_a_frozen_terminal_does_not_block_the_other_broker"]},
    "failures": {"test_failure_drills.py": [
        "test_disconnect_with_an_open_trade", "test_stale_feed_blocks_entries",
        "test_market_gaps_through_the_stop", "test_news_blackout_blocks_entries_only",
        "test_spread_spike_blocks_both_directions", "test_unclear_broker_answer",
        "test_database_outage", "test_both_brokers_share_the_risk",
        "test_restart_with_an_open_trade", "test_weekend"]},
    "lookahead": {"test_backtest.py": ["test_stage_a_no_look_ahead_and_cache"]},
}


def tests_present(key: str, root: Path = ROOT) -> tuple[bool, list[str]]:
    missing, found = [], []
    for fname, names in TESTS[key].items():
        p = root / "tests" / fname
        text = p.read_text(encoding="utf-8") if p.exists() else ""
        for n in names:
            (found if f"def {n}(" in text else missing).append(f"{fname}::{n}")
    return not missing, ([f"automated tests: {', '.join(found)}"] if found else []) + \
        ([f"MISSING tests: {', '.join(missing)}"] if missing else [])


def latest_report(kind: str, account_id: int, reports: Path) -> tuple[Path, dict] | None:
    runs = sorted(reports.glob(f"{kind}-acc{account_id}-*/results.json"))
    if not runs:
        return None
    return runs[-1].parent, json.loads(runs[-1].read_text(encoding="utf-8"))


def _accounts(db: Session) -> list[TradingAccount]:
    return list(db.scalars(select(TradingAccount).where(TradingAccount.is_active.is_(True))
                           .order_by(TradingAccount.id)))


# ---- 13.1 criteria --------------------------------------------------------------------------
def check_trading_evidence(db: Session, accounts, since) -> list[Check]:
    stops = Check("stops", "13.1",
                  "Every opened position has broker-confirmed stop-loss protection", PASS)
    sizing = Check("sizing", "13.1", "Position size respects 1% risk and the portfolio limit", PASS)
    opened_total = 0
    for acc in accounts:
        lim = db.scalar(select(RiskSetting).where(RiskSetting.is_active.is_(True),
                                                  RiskSetting.approved.is_(True))
                        .order_by(RiskSetting.account_id.is_(None), RiskSetting.version.desc()))
        q = execution_quality(db, acc.id, since, float(lim.risk_per_trade_pct) if lim else None)
        opened_total += q["opened"]
        tag = f"{acc.broker.code.value} {acc.login}"
        if q["stops_unconfirmed_trade_ids"] or q["open_unprotected_now"]:
            stops.status = FAIL
            stops.evidence.append(f"{tag}: unconfirmed stops on trades "
                                  f"{q['stops_unconfirmed_trade_ids']}, unprotected now "
                                  f"{q['open_unprotected_now']}")
        else:
            stops.evidence.append(f"{tag}: {q['stops_confirmed']}/{q['opened']} stops confirmed"
                                  + (f", max {q['stop_confirm_seconds_max']}s"
                                     if q["stop_confirm_seconds_max"] is not None else ""))
        if lim is None:
            sizing.status = FAIL
            sizing.evidence.append(f"{tag}: no approved risk limits")
        elif float(lim.risk_per_trade_pct) > 1.0:
            sizing.status = FAIL
            sizing.evidence.append(f"{tag}: risk per trade set to {lim.risk_per_trade_pct}%")
        if q["risk_over_limit_trade_ids"]:
            sizing.status = FAIL
            sizing.evidence.append(f"{tag}: trades over the limit {q['risk_over_limit_trade_ids']}")
        else:
            sizing.evidence.append(f"{tag}: max planned risk {q['risk_pct_max']}% "
                                   f"(limit {q['risk_limit_pct']}%)")
    if opened_total == 0:
        for c in (stops, sizing):
            if c.status == PASS:
                c.status = PENDING
                c.evidence.append("no demo positions opened yet")
    return [stops, sizing]


def check_tested(db: Session, since) -> list[Check]:
    out = []
    specs = [("duplicates", "Duplicate signals/orders are prevented"),
             ("isolation", "Both broker workers are isolated and independently recoverable"),
             ("orders", "Rejected, partially filled and modified orders are handled and "
                        "reconciled"),
             ("limits", "Daily loss and drawdown controls block new entries"),
             ("restart", "The system can restart and reconcile its state against both brokers"),
             ("once", "An order is sent at most once and both brokers share one risk limit"),
             ("failures", "Disconnects, stale prices, gaps, news, spread spikes, unclear broker "
                          "answers and database outages are handled safely")]
    for key, title in specs:
        ok, ev = tests_present(key)
        out.append(Check(key, "13.1", title, PASS if ok else FAIL, ev))
    dup = db.execute(select(Trade.broker_position_ticket, func.count())
                     .where(Trade.broker_position_ticket.is_not(None))
                     .group_by(Trade.broker_position_ticket).having(func.count() > 1)).all()
    if dup:
        out[0].status = FAIL
        out[0].evidence.append(f"duplicate position tickets in the database: {dup}")
    ev = dict(db.execute(select(TradeEvent.event_type, func.count())
                         .where(TradeEvent.occurred_at >= since)
                         .group_by(TradeEvent.event_type)).all())
    seen = {k.value: v for k, v in ev.items() if k in (
        TradeEventType.ORDER_REJECTED, TradeEventType.PARTIAL_FILL, TradeEventType.RECONCILED,
        TradeEventType.SL_MODIFIED, TradeEventType.EMERGENCY_CLOSE)}
    out[2].evidence.append(f"seen in demo trading: {seen or 'none yet'}")
    return out


def check_backtest(accounts, reports: Path) -> Check:
    c = Check("backtest", "13.1", "Backtesting avoids look-ahead bias and uses out-of-sample "
              "validation", PASS)
    ok, ev = tests_present("lookahead")
    c.evidence += ev
    if not ok:
        c.status = FAIL
    for acc in accounts:
        r = latest_report("backtest", acc.id, reports)
        tag = f"{acc.broker.code.value} {acc.login}"
        if r is None:
            c.status = FAIL
            c.evidence.append(f"{tag}: no backtest report (python -m app.backtest.run "
                              f"--account {acc.id})")
            continue
        path, data = r
        res = data["results"].get(data["chosen"], {})
        oos = res.get("out_of_sample", {})
        c.evidence.append(f"{tag}: {path.name}, {data['period'][0][:10]}..{data['period'][1][:10]}"
                          f", out-of-sample {oos.get('trades')} trades, "
                          f"{oos.get('expectancy_r')}R {oos.get('expectancy_r_ci95')}")
    return c


def check_edge() -> Check:
    """Working software is not a reason to risk money: the strategy itself must have shown a
    positive result after costs on data it was not chosen on."""
    c = Check("edge", "13.1", "The strategy has shown an edge after costs on unseen data", PASS)
    for s in STRATEGIES.values():
        if s.tradable:
            c.evidence.append(f"{s.title}: {s.evidence}")
            if not s.edge_shown:
                c.status = FAIL
    return c


def check_forward(db: Session, accounts, since, reports: Path, now: datetime) -> Check:
    c = Check("forward", "13.1", "Demo forward testing shows stable behaviour over a meaningful "
              f"period (>= {FORWARD_MIN_DAYS} days, >= {FORWARD_MIN_TRADES} closed trades per "
              f"account, parity >= {PARITY_MIN_PCT:.0f}%, running >= {COVERAGE_MIN_PCT:.0f}% of "
              "market hours)", PASS)
    if since is None:
        c.status = PENDING
        c.evidence.append("automated demo trading has never been switched on")
        return c
    days = (now - since).total_seconds() / 86400
    c.evidence.append(f"automated demo trading since {since:%Y-%m-%d %H:%M} UTC ({days:.1f} days)")
    if days < FORWARD_MIN_DAYS:
        c.status = PENDING
    for acc in accounts:
        tag = f"{acc.broker.code.value} {acc.login}"
        n = db.scalar(select(func.count()).select_from(Trade).where(
            Trade.account_id == acc.id, Trade.status == TradeStatus.CLOSED,
            Trade.opened_at >= since)) or 0
        line = f"{tag}: {n} closed demo trades"
        if n < FORWARD_MIN_TRADES and c.status == PASS:
            c.status = PENDING
        r = latest_report("forward", acc.id, reports)
        if r is None:
            line += "; no forward report yet (python -m app.validation.forward --account " \
                    f"{acc.id})"
            if c.status == PASS:
                c.status = PENDING
        else:
            path, data = r
            p = data.get("parity") or {}
            line += f"; {path.name}: parity {p.get('agreement_pct')}%, {data.get('consistency')}"
            if p.get("agreement_pct") is not None and p["agreement_pct"] < PARITY_MIN_PCT:
                c.status = FAIL if days >= FORWARD_MIN_DAYS else c.status
                line += " (parity below target: investigate the listed differences)"
            cov = (data.get("continuity") or {}).get("coverage_pct")
            line += f"; running {cov}% of market hours"
            if (cov is None or cov < COVERAGE_MIN_PCT) and c.status == PASS:
                c.status = PENDING
            ex = data.get("execution", {})
            if ex.get("emergency_closes") or ex.get("stop_verification_failures"):
                line += (f"; {ex.get('emergency_closes')} emergency closes, "
                         f"{ex.get('stop_verification_failures')} stop verification failures "
                         "(review each one)")
        c.evidence.append(line)
    return c


def check_operations(db: Session, accounts, root: Path, now: datetime, s: Settings) -> list[Check]:
    docs = Check("ops_docs", "13.1", "Operator controls, logs, alerts, backups and recovery "
                 "procedures are documented", PASS)
    doc = root / "docs" / "OPERATIONS.md"
    if doc.exists():
        text = doc.read_text(encoding="utf-8").lower()
        missing = [w for w in ("emergency stop", "backup", "restore", "alert", "recovery", "log")
                   if w not in text]
        docs.evidence.append("docs/OPERATIONS.md present" + (f", missing topics {missing}"
                                                              if missing else ""))
        if missing:
            docs.status = FAIL
    else:
        docs.status = FAIL
        docs.evidence.append("docs/OPERATIONS.md missing")

    backup = Check("backups", "ops", f"A database backup exists and is newer than "
                   f"{int(BACKUP_MAX_AGE.total_seconds() // 3600)} hours", PASS)
    files = sorted((root / "backups").glob("trading-*.dump"), key=lambda p: p.stat().st_mtime)
    if not files:
        backup.status = FAIL
        backup.evidence.append("no backups in backups/ (scripts\\backup_db.ps1)")
    else:
        age = now - datetime.fromtimestamp(files[-1].stat().st_mtime, UTC)
        backup.evidence.append(f"latest {files[-1].name}, {age.total_seconds() / 3600:.1f} h old, "
                               f"{len(files)} kept")
        if age > BACKUP_MAX_AGE:
            backup.status = WARN

    alerts = Check("alerts", "ops", "Critical events raise an alert outside the dashboard", PASS)
    if s.alert_webhook_url or s.alert_desktop:
        alerts.evidence.append("alerts: " + ", ".join(
            x for x, on in (("webhook", s.alert_webhook_url), ("desktop popup", s.alert_desktop))
            if on) + f"; log {s.log_dir}/alerts.log")
    else:
        alerts.status = WARN
        alerts.evidence.append("only logs/alerts.log: set ALERT_DESKTOP=true and/or "
                               "ALERT_WEBHOOK_URL so someone is told")

    hb = Check("heartbeat", "ops", "Both broker workers are running (heartbeat < 5 min)", PASS)
    for acc in accounts:
        last = db.scalar(select(func.max(AccountSnapshot.taken_at))
                         .where(AccountSnapshot.account_id == acc.id))
        tag = f"{acc.broker.code.value} {acc.login}"
        if last is None or now - last.replace(tzinfo=last.tzinfo or UTC) > HEARTBEAT_MAX_AGE:
            hb.status = FAIL
            hb.evidence.append(f"{tag}: last heartbeat {last or 'never'}")
        else:
            hb.evidence.append(f"{tag}: heartbeat {last:%H:%M:%S} UTC")

    news = Check("news", "ops", "Economic calendar loaded for the coming week (news blackouts "
                 "active)", PASS)
    upcoming = db.scalar(select(func.count()).select_from(NewsEvent).where(
        NewsEvent.scheduled_at >= now, NewsEvent.scheduled_at < now + timedelta(days=7))) or 0
    news.evidence.append(f"{upcoming} events in the next 7 days; provider "
                         f"{s.news_provider or 'none configured'}")
    if upcoming == 0:
        news.status = FAIL
        news.evidence.append("no calendar: entries are NOT blocked around news")
    return [docs, backup, alerts, hb, news]


def check_security(db: Session, root: Path, s: Settings) -> list[Check]:
    out = []
    live = Check("live_blocked", "security", "Live trading stays blocked (demo phase)", PASS,
                 [f"LIVE_TRADING_ALLOWED={s.live_trading_allowed}, ALLOW_LIVE_ACCOUNT_CONNECTION="
                  f"{s.allow_live_account_connection}, TRADING_MODE={s.trading_mode.value}"])
    live_accs = db.scalar(select(func.count()).select_from(TradingAccount).where(
        TradingAccount.mode == AccountMode.LIVE, TradingAccount.is_active.is_(True))) or 0
    if s.live_trading_allowed or s.allow_live_account_connection or live_accs:
        live.status = FAIL
        live.evidence.append(f"active live accounts: {live_accs}")
    out.append(live)

    auth = Check("auth", "security", "Dashboard/API require login; signing key is strong", PASS)
    ops = db.scalar(select(func.count()).select_from(User).where(User.role == "operator",
                                                                 User.is_active.is_(True))) or 0
    auth.evidence.append(f"AUTH_ENABLED={s.auth_enabled}, active operators {ops}")
    if not s.auth_enabled or ops == 0:
        auth.status = FAIL
    if s.secret_key and len(s.secret_key) < 32:
        auth.status = FAIL
        auth.evidence.append("SECRET_KEY shorter than 32 characters")
    out.append(auth)

    net = Check("network", "security", "API and database listen on localhost only", PASS)
    script = (root / "scripts" / "start_trading.ps1")
    s_text = script.read_text(encoding="utf-8") if script.exists() else ""
    hosts = re.findall(r"--host\s+(\S+)", s_text)
    net.evidence.append(f"start script API host {hosts or 'not found'}")
    if not hosts or any(h != "127.0.0.1" for h in hosts):
        net.status = FAIL
    compose = (root / "docker-compose.yml")
    c_text = compose.read_text(encoding="utf-8") if compose.exists() else ""
    ports = re.findall(r'-\s*"([^"]+:\d+)"', c_text)
    net.evidence.append(f"database ports {ports}")
    if any(not p.startswith("127.0.0.1:") for p in ports):
        net.status = FAIL
    out.append(net)

    secrets = Check("secrets", "security", "No broker passwords stored; default database "
                    "password changed", PASS)
    env = root / ".env"
    env_text = env.read_text(encoding="utf-8") if env.exists() else ""
    for line in env_text.splitlines():
        k, _, v = line.partition("=")
        if re.search(r"MT5.*PASS|BROKER.*PASS", k.strip(), re.I) and v.strip():
            secrets.status = FAIL
            secrets.evidence.append(f".env sets {k.strip()}: broker passwords must not be stored")
    if "change_me_local_only" in s.database_url:
        secrets.status = WARN if secrets.status == PASS else secrets.status
        secrets.evidence.append("database still uses the default password (fine on this PC; "
                                "change it before a VPS)")
    gi = root / ".gitignore"
    if ".env" not in (gi.read_text(encoding="utf-8") if gi.exists() else ""):
        secrets.status = FAIL
        secrets.evidence.append(".env is not in .gitignore")
    leaks = []
    for p in (root / s.log_dir).glob("*.log") if (root / s.log_dir).exists() else []:
        try:
            if re.search(r"password\s*[=:]\s*\S{4,}", p.read_text(encoding="utf-8",
                                                                   errors="ignore"), re.I):
                leaks.append(p.name)
        except OSError:
            pass
    if leaks:
        secrets.status = FAIL
        secrets.evidence.append(f"password-like text in logs: {leaks}")
    if secrets.status == PASS:
        secrets.evidence.append("no broker password in .env or logs; .env git-ignored")
    out.append(secrets)
    return out


def evaluate(db: Session, now: datetime | None = None, root: Path = ROOT,
             settings: Settings | None = None) -> dict:
    now = now or datetime.now(UTC)
    s = settings or get_settings()
    reports = root / "reports"
    accounts = _accounts(db)
    since = go_live_time(db)
    since = since.replace(tzinfo=since.tzinfo or UTC) if since else None
    evidence_since = since or now - timedelta(days=3650)
    checks: list[Check] = []
    checks += check_trading_evidence(db, accounts, evidence_since)
    checks += check_tested(db, evidence_since)
    checks.append(check_backtest(accounts, reports))
    checks.append(check_edge())
    checks.append(check_forward(db, accounts, since, reports, now))
    checks += check_operations(db, accounts, root, now, s)
    checks += check_security(db, root, s)
    counts = {k: sum(1 for c in checks if c.status == k) for k in (PASS, FAIL, PENDING, WARN)}
    ready = counts[FAIL] == counts[PENDING] == counts[WARN] == 0
    signals = db.scalar(select(func.count()).select_from(TradingSignal)) or 0
    return {"evaluated_at": now.isoformat(), "ready_for_controlled_live_use": ready,
            "counts": counts, "signals_recorded": signals,
            "note": "Passing does not enable live trading; that remains an explicit operator "
                    "decision outside this system.",
            "checks": [asdict(c) for c in checks]}


def render(r: dict) -> str:
    mark = {PASS: "PASS   ", FAIL: "FAIL   ", PENDING: "PENDING", WARN: "WARN   "}
    ready = "YES" if r["ready_for_controlled_live_use"] else "NO"
    lines = [f"Readiness for controlled live use: {ready}   {r['counts']}", ""]
    group = None
    for c in r["checks"]:
        if c["group"] != group:
            group = c["group"]
            lines.append({"13.1": "Spec 13.1 criteria", "ops": "Operations",
                          "security": "Security"}[group])
        lines.append(f"  [{mark[c['status']]}] {c['title']}")
        lines += [f"             - {e}" for e in c["evidence"]]
    lines += ["", r["note"]]
    return "\n".join(lines)


def main(argv=None) -> int:
    from app.db.session import SessionLocal

    with SessionLocal() as db:
        r = evaluate(db)
    print(render(r))
    out = ROOT / "reports" / "readiness-latest.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(r, indent=2, default=str), encoding="utf-8")
    return 0 if r["ready_for_controlled_live_use"] else 1


if __name__ == "__main__":
    sys.exit(main())
