"""Moving the system to another computer. Used by scripts/prepare_move.ps1 and setup_pc.ps1.

    python -m app.ops.move retire       old computer: refuse while trades are open, else switch
                                        automated trading off
    python -m app.ops.move state        is the database empty, or does it hold data?
    python -m app.ops.move activate     new computer, after restoring: trading off, and trade
                                        numbers moved clear of any the old computer could use
    python -m app.ops.move terminals    find the MT5 terminals and write their paths to .env
    python -m app.ops.move test         the whole test suite, PostgreSQL tests included
    python -m app.ops.move check        is this computer ready? (--terminals also logs in)

Two computers must never trade the same accounts. The old one is retired first: data/RETIRED.txt
stops its workers from starting. As a second line of defence the execution engine refuses new
trades while a position with our magic number is not in its own database.
"""

import argparse
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import create_engine, func, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings

RETIRED = Path("data") / "RETIRED.txt"
TRADE_ID_GAP = 1000
TEST_DB = "ats_setup_test"
BROKERS = {"RCG": ("RCG_MT5_TERMINAL_PATH", ("rcg",)),
           "EXNESS": ("EXNESS_MT5_TERMINAL_PATH", ("exness",))}


def retired() -> str | None:
    """Why this copy must not trade, or None."""
    if not RETIRED.exists():
        return None
    return (f"this computer was retired: {RETIRED.read_text(encoding='utf-8').strip()} To use it "
            f"again, first make sure no other computer runs the bot, then run "
            f"scripts\\prepare_move.ps1 -Undo")


# ---- old and new computer: database ---------------------------------------------------------
def open_business(db: Session) -> list[str]:
    """Trades and reserved risk that are not finished."""
    from app.execution.monitor import WATCHED
    from app.models import RiskReservation, Trade
    from app.risk.engine import OPEN
    out = [f"trade {t.id} is {t.status.value} (ticket {t.broker_position_ticket})"
           for t in db.scalars(select(Trade).where(Trade.status.in_(WATCHED)))]
    n = db.scalar(select(func.count()).select_from(RiskReservation).where(
        RiskReservation.status.in_(OPEN), RiskReservation.trade_id.is_(None)))
    return out + ([f"{n} risk reservation(s) without a trade"] if n else [])


def retire(db: Session) -> list[str]:
    """Switch automated trading off so the copy that moves starts switched off too. Returns what
    is in the way (then nothing is changed)."""
    from app.services import controls
    problems = open_business(db)
    if not problems:
        controls.disable_auto_trading(db, "move", "moving to another computer")
    return problems


def state(url: str) -> str:
    """empty | data | old (tables, but not from this system)"""
    e = create_engine(url)
    try:
        with e.connect() as c:
            tables = inspect(c).get_table_names()
            if not tables:
                return "empty"
            if "trading_accounts" not in tables:
                return "old"
            return "data"
    finally:
        e.dispose()


def activate(db: Session) -> dict:
    from app.domain import AuditCategory, Severity
    from app.models import Trade, TradingSignal
    from app.services import controls
    from app.services.reporting import audit
    controls.disable_auto_trading(db, "setup", "new computer: switch on after the checks")
    last = db.scalar(select(func.max(Trade.id))) or 0
    if db.get_bind().dialect.name == "postgresql":
        # Order comments are "ats:<trade id>". A gap keeps numbers from a forgotten second copy
        # apart from ours. Only ever moves forward.
        db.execute(text("SELECT setval(pg_get_serial_sequence('trades', 'id'), GREATEST("
                        "(SELECT last_value FROM trades_id_seq), :n))"),
                   {"n": last + TRADE_ID_GAP})
    audit(db, AuditCategory.CONTROL, "setup", "installation_activated",
          "Set up on a new computer; automated trading is off", Severity.WARNING, actor="setup")
    db.commit()
    return {"signals": db.scalar(select(func.count()).select_from(TradingSignal)),
            "trades": db.scalar(select(func.count()).select_from(Trade))}


# ---- new computer: terminals ------------------------------------------------------------------
def find_terminals(roots: list[Path] | None = None) -> list[Path]:
    if roots is None:
        roots = [Path(os.environ[v]) for v in ("ProgramFiles", "ProgramFiles(x86)")
                 if os.environ.get(v)]
    found = []
    for root in roots:
        if root.is_dir():
            found += [p for d in sorted(root.iterdir()) if d.is_dir()
                      for p in [d / "terminal64.exe"] if p.is_file()]
    return found


def set_env(path: Path, key: str, value: str) -> None:
    """Change one line of .env and leave every other byte as it is."""
    raw = path.read_bytes().decode("utf-8")
    nl = "\r\n" if "\r\n" in raw else "\n"
    line, pattern = f"{key}={value}", re.compile(rf"^{re.escape(key)}=.*?(?=\r?$)", re.M)
    if pattern.search(raw):
        raw = pattern.sub(lambda _: line, raw, count=1)
    else:
        raw = raw + ("" if raw.endswith("\n") or not raw else nl) + line + nl
    path.write_bytes(raw.encode("utf-8"))


def choose_terminals(env: Path, s: Settings, found: list[Path], ask=input, say=print) -> bool:
    """Keep paths that exist. Otherwise take the folder that names the broker, then the only one
    left, else ask. `check --terminals` later proves which broker each one is logged in to."""
    chosen = {c: Path(p) for c in BROKERS if (p := s.terminal_path(c)) and Path(p).is_file()}
    for c, p in chosen.items():
        say(f"  {c}: {p}")

    def free() -> list[Path]:
        used = {str(p).lower() for p in chosen.values()}
        return [f for f in found if str(f).lower() not in used]

    def take(code: str, path: Path, why: str) -> None:
        chosen[code] = path
        set_env(env, BROKERS[code][0], str(path))
        say(f"  {code}: {path} ({why}; saved to .env)")

    for code, (_, words) in BROKERS.items():
        named = [f for f in free() if any(w in str(f.parent).lower() for w in words)]
        if code not in chosen and len(named) == 1:
            take(code, named[0], "named after the broker")
    for code in BROKERS:
        if code in chosen:
            continue
        left = free()
        if len(left) == 1 and len(chosen) == len(BROKERS) - 1:
            take(code, left[0], "the only other terminal here")
            continue
        answer = ""
        if left:
            say(f"  {code}: which of these is the {code} terminal?")
            for n, f in enumerate(left, 1):
                say(f"    {n}. {f}")
            try:
                answer = ask("  Number (Enter to skip): ").strip()
            except EOFError:
                say("")
        if answer.isdigit() and 1 <= int(answer) <= len(left):
            take(code, left[int(answer) - 1], "your choice")
        else:
            say(f"  [FIX] {code}: no terminal set. Install it, then run the setup again")
    return len(chosen) == len(BROKERS)


# ---- new computer: tests and checks --------------------------------------------------------------
def run_tests(url: str) -> int:
    """pytest with a disposable PostgreSQL database next to the real one."""
    u = make_url(url)
    admin = create_engine(u, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as c:
            c.execute(text(f"DROP DATABASE IF EXISTS {TEST_DB}"))
            c.execute(text(f"CREATE DATABASE {TEST_DB}"))
        env = {**os.environ, "TEST_POSTGRES_URL":
               u.set(database=TEST_DB).render_as_string(hide_password=False)}
        return subprocess.run([sys.executable, "-m", "pytest", "-q"], env=env).returncode
    finally:
        with admin.connect() as c:
            c.execute(text(f"DROP DATABASE IF EXISTS {TEST_DB}"))
        admin.dispose()


@dataclass
class Check:
    name: str
    ok: bool
    detail: str


def safety_checks(s: Settings) -> list[Check]:
    live = s.live_trading_allowed or s.allow_live_account_connection or \
        s.trading_mode.value != "demo"
    return [Check("Real money is blocked", not live, f"mode {s.trading_mode.value}"),
            Check("Dashboard needs a login", s.auth_enabled, f"AUTH_ENABLED={s.auth_enabled}"),
            Check("Workers don't open terminals", not s.mt5_auto_launch,
                  f"MT5_AUTO_LAUNCH={s.mt5_auto_launch}"),
            Check("This copy is not retired", retired() is None, retired() or "ok")]


def database_checks(db: Session) -> list[Check]:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from app.models import TradingControl, User
    head = ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
    at = db.scalar(text("SELECT version_num FROM alembic_version")) \
        if inspect(db.get_bind()).has_table("alembic_version") else None
    ctl = db.get(TradingControl, 1)
    ops = db.scalar(select(func.count()).select_from(User).where(
        User.role == "operator", User.is_active.is_(True)))
    work = open_business(db)
    return [Check("Database matches the code", at == head, f"database {at}, code {head}"),
            Check("Automated trading is off", bool(ctl) and not ctl.auto_trading_enabled,
                  "switch it on from the dashboard after the checks"),
            Check("No open trades", not work, "; ".join(work) or "none"),
            Check("A dashboard user exists", bool(ops), f"{ops} operator(s)")]


def terminal_checks(s: Settings, mt5=None) -> list[Check]:
    """Read-only: attaches to terminals that are already open, never starts one."""
    from app.brokers.interfaces import BrokerError
    from app.brokers.mt5_adapter import MT5Adapter
    if mt5 is None:
        import MetaTrader5 as mt5
    out = []
    for code, (_, words) in BROKERS.items():
        name, path = f"{code} terminal", s.terminal_path(code)
        if not path or not Path(path).is_file():
            out.append(Check(name, False, "path not set, or the file is not there"))
            continue
        a = MT5Adapter(mt5, path, s.mt5_connect_timeout_ms)
        try:
            acc = a.connect()
            problems = []
            if not acc.is_demo:
                problems.append("this is NOT a demo account")
            if not any(w in acc.company.lower() for w in words):
                problems.append(f"logged in at {acc.company}, not {code}")
            if not acc.trade_allowed:
                problems.append("Algo Trading is off")
            out.append(Check(name, not problems, "; ".join(problems)
                             or f"demo account connected ({acc.currency}), Algo Trading on"))
        except BrokerError as exc:
            out.append(Check(name, False, str(exc)))
        finally:
            a.disconnect()
    return out


def show(checks: list[Check]) -> bool:
    for c in checks:
        print(f"  [{'ok' if c.ok else 'FIX'}] {c.name}: {c.detail}")
    return all(c.ok for c in checks)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Move the trading system to another computer")
    ap.add_argument("action", choices=["retire", "state", "activate", "terminals", "test", "check"])
    ap.add_argument("--terminals", action="store_true", help="check: also connect to MT5")
    args = ap.parse_args(argv)
    s = get_settings()
    if args.action == "state":
        print(state(s.database_url))
        return 0
    if args.action == "terminals":
        return 0 if choose_terminals(Path(".env"), s, find_terminals()) else 1
    if args.action == "test":
        return run_tests(s.database_url)

    from app.db.session import SessionLocal
    with SessionLocal() as db:
        if args.action == "retire":
            problems = retire(db)
            for p in problems:
                print(f"  {p}")
            if problems:
                print("Close these first (dashboard: Controls), then try again.")
            return 1 if problems else 0
        if args.action == "activate":
            print("  restored: {signals} signals, {trades} trades; trading is off".format(
                **activate(db)))
            return 0
        ok = show(safety_checks(s) + database_checks(db))
    if args.terminals:
        ok = show(terminal_checks(s)) and ok
    print(f"Checked {datetime.now(UTC):%Y-%m-%d %H:%M} UTC: "
          + ("no problems found." if ok else "fix the lines marked FIX."))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
