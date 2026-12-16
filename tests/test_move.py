"""Moving to another computer, and the guards against two computers trading the same accounts."""
# ruff: noqa: F811  (the `world` fixture is imported)

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from app.core.config import Settings
from app.models import Trade, TradingControl
from app.ops import move
from app.services import controls
from tests.test_execution import ON, audits, execute, monitor, world  # noqa: F401
from tests.test_risk_engine import signal

ROOT = Path(__file__).resolve().parents[1]


# ---- two computers ---------------------------------------------------------------------------
def test_position_of_another_copy_blocks_new_trades(db, world):
    f = world["fake"]
    f.order_send({"action": 1, "symbol": "US30m", "volume": 1.0, "type": 0, "price": 2650.4,
                  "sl": 2640.0, "magic": ON.magic_number, "comment": "ats:812"})
    n = len(f.sent)
    out = execute(db, world, signal(db, world))               # another market, same account
    assert out.status == "rejected" and "another computer" in out.message
    assert len(f.sent) == n and audits(db, "second_copy_suspected") == 1


def test_our_own_positions_are_recognised(db, world):
    """Including one whose ticket never reached us."""
    assert execute(db, world, signal(db, world)).status == "open"
    assert execute(db, world, signal(db, world, "US30m")).status == "open"
    world["fake"].silent_fills = True
    world["fake"].hide_positions = 0
    out = execute(db, world, signal(db, world, "USTECm"))
    assert out.status in ("submitted", "rejected") and "another computer" not in out.message


def test_positions_opened_by_hand_do_not_block(db, world):
    world["fake"].order_send({"action": 1, "symbol": "US30m", "volume": 1.0, "type": 0,
                              "price": 2650.4, "sl": 0.0, "magic": 0, "comment": ""})
    assert execute(db, world, signal(db, world)).status == "open"


def test_retired_computer_does_not_start(tmp_path, monkeypatch):
    from app.brokers import supervisor, worker
    marker = tmp_path / "RETIRED.txt"
    monkeypatch.setattr(move, "RETIRED", marker)
    assert move.retired() is None
    marker.write_text("moved to another computer on 2026-12-20 10:00.")
    assert "2026-12-20" in move.retired()
    assert supervisor.main() == 3
    assert worker.main(["--broker", "RCG", "--once"]) == 3


# ---- old computer ------------------------------------------------------------------------------
def test_retiring_waits_for_open_trades(db, world):
    t = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    db.commit()
    assert any(f"trade {t.id} is open" in p for p in move.retire(db))
    assert db.get(TradingControl, 1).auto_trading_enabled        # nothing changed
    world["fake"].close(t.broker_position_ticket, 2640.0)
    monitor(db, world, later=timedelta(minutes=1))
    assert move.retire(db) == []
    assert not db.get(TradingControl, 1).auto_trading_enabled


# ---- new computer ------------------------------------------------------------------------------
def test_activating_leaves_trading_off(db, world):
    controls.get_controls(db).auto_trading_enabled = True
    signal(db, world)
    db.commit()
    assert move.activate(db)["signals"] == 1
    assert not db.get(TradingControl, 1).auto_trading_enabled
    assert audits(db, "installation_activated") == 1


def test_database_state(tmp_path, db):
    from sqlalchemy import create_engine, text

    from app.core.config import get_settings
    assert move.state(get_settings().database_url) == "data"
    url = f"sqlite:///{(tmp_path / 'x.db').as_posix()}"
    assert move.state(url) == "empty"
    e = create_engine(url)
    with e.begin() as c:
        c.execute(text("create table something_else (id int)"))
    e.dispose()
    assert move.state(url) == "old"


@pytest.mark.parametrize("nl", ["\n", "\r\n"])
def test_env_changes_one_line_only(tmp_path, nl):
    env = tmp_path / ".env"
    before = nl.join(["# café – keep", "A=1", r"RCG_MT5_TERMINAL_PATH=C:\old\1", "B=x=y", ""])
    env.write_bytes(before.encode("utf-8"))
    new = r"C:\Program Files\MT5 \1 new\terminal64.exe"
    move.set_env(env, "RCG_MT5_TERMINAL_PATH", new)
    assert env.read_bytes().decode("utf-8") == before.replace(r"C:\old\1", new)
    move.set_env(env, "NEW_KEY", "5")
    assert env.read_bytes().decode("utf-8").endswith(f"B=x=y{nl}NEW_KEY=5{nl}")


def _terminals(tmp_path, *names):
    for n in names:
        (tmp_path / n).mkdir()
        (tmp_path / n / "terminal64.exe").write_text("")
    return move.find_terminals([tmp_path])


def _pick(tmp_path, names, answers=()):
    env, left = tmp_path / ".env", list(answers)
    env.write_text("EXNESS_MT5_TERMINAL_PATH=Z:\\gone\\terminal64.exe\n")
    s = Settings(_env_file=None, exness_mt5_terminal_path="Z:\\gone\\terminal64.exe")

    def ask(_q):
        if not left:
            raise EOFError
        return left.pop(0)
    ok = move.choose_terminals(env, s, _terminals(tmp_path, *names), ask=ask,
                               say=lambda *_: None)
    return ok, dict(x.split("=", 1) for x in env.read_text().splitlines())


def test_the_usual_two_terminals_need_no_question(tmp_path):
    ok, env = _pick(tmp_path, ["MetaTrader 5", "MetaTrader 5 EXNESS"])
    assert ok and "MetaTrader 5 EXNESS" in env["EXNESS_MT5_TERMINAL_PATH"]
    assert env["RCG_MT5_TERMINAL_PATH"].endswith(str(Path("MetaTrader 5") / "terminal64.exe"))


def test_a_third_terminal_makes_it_ask(tmp_path):
    ok, env = _pick(tmp_path, ["MetaTrader 5", "MetaTrader 5 EXNESS", "Other MT5"], ["2"])
    assert ok and "Other MT5" in env["RCG_MT5_TERMINAL_PATH"]


def test_no_answer_is_not_a_crash(tmp_path):
    ok, env = _pick(tmp_path, ["MetaTrader 5", "MetaTrader 5 EXNESS", "Other MT5"])
    assert not ok and "RCG_MT5_TERMINAL_PATH" not in env


def test_missing_terminal_is_reported(tmp_path):
    env = tmp_path / ".env"
    env.write_text("")
    s = Settings(_env_file=None)
    assert not move.choose_terminals(env, s, [], ask=lambda q: "", say=lambda *_: None)
    assert env.read_text() == ""


def test_terminal_check_catches_the_usual_mistakes(tmp_path):
    from tests.fake_mt5 import FakeMT5
    exe = tmp_path / "terminal64.exe"
    exe.write_text("")
    s = Settings(_env_file=None, exness_mt5_terminal_path=str(exe),
                 rcg_mt5_terminal_path=str(exe))
    by = {c.name: c for c in move.terminal_checks(s, FakeMT5())}
    assert by["EXNESS terminal"].ok and "Algo Trading on" in by["EXNESS terminal"].detail
    assert not by["RCG terminal"].ok and "not RCG" in by["RCG terminal"].detail   # swapped
    live, off = FakeMT5(demo=False), FakeMT5()
    off.algo_trading = False
    assert "NOT a demo" in move.terminal_checks(s, live)[1].detail
    assert "Algo Trading is off" in move.terminal_checks(s, off)[1].detail
    assert not move.terminal_checks(Settings(_env_file=None), FakeMT5())[0].ok


def test_safety_checks():
    assert all(c.ok for c in move.safety_checks(
        Settings(_env_file=None, auth_enabled=True)))
    s = Settings(_env_file=None, live_trading_allowed=True, auth_enabled=False)
    assert sum(not c.ok for c in move.safety_checks(s)) == 2


# ---- the scripts ---------------------------------------------------------------------------------
def test_container_name_does_not_depend_on_the_folder():
    """GitHub's copy downloads into a differently named folder."""
    assert "name: automated-trading-system\n" in (ROOT / "docker-compose.yml").read_text()
    assert '"automated-trading-system-db-1"' in (ROOT / "scripts" / "common.ps1").read_text()


def test_scripts_are_plain_ascii():
    for p in (ROOT / "scripts").glob("*.ps1"):
        assert p.read_bytes().isascii(), p.name


def test_locked_versions_cover_every_requirement():
    import re

    def names(f):
        return {re.split(r"[\[><=;\s#]", x.strip())[0].lower().replace("_", "-")
                for x in (ROOT / f).read_text().splitlines()
                if x.strip() and not x.strip().startswith("#")}
    lock = (ROOT / "requirements.lock.txt").read_text()
    assert names("requirements.txt") <= names("requirements.lock.txt")
    assert all("==" in x for x in lock.splitlines() if x and not x.startswith("#"))


def test_trades_are_still_empty_after_a_rejected_second_copy(db, world):
    world["fake"].order_send({"action": 1, "symbol": "XAUUSDm", "volume": 1.0, "type": 0,
                              "price": 2650.4, "sl": 2640.0, "magic": ON.magic_number,
                              "comment": "ats:1"})
    execute(db, world, signal(db, world))
    assert db.scalar(select(Trade)) is None
