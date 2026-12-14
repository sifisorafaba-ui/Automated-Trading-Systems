import sys
import time
from datetime import timedelta

from sqlalchemy import func, select

from app.brokers.mt5_adapter import MT5Adapter
from app.brokers.supervisor import Supervisor
from app.brokers.worker import INITIAL_BARS, BrokerWorker
from app.core.config import Settings
from app.db.session import SessionLocal
from app.domain import (
    AccountMode,
    BrokerCode,
    ConnectionStatus,
    MappingSource,
    Timeframe,
)
from app.models import (
    AccountSnapshot,
    AuditEvent,
    BrokerSymbol,
    Candle,
    TradingAccount,
)
from tests.fake_mt5 import FakeMT5, sym

SETTINGS = Settings(_env_file=None, rcg_mt5_terminal_path="C:/MT5/RCG/terminal64.exe",
                    exness_mt5_terminal_path="C:/MT5/Exness/terminal64.exe")

RCG_SYMBOLS = [sym("XAUUSD"), sym("US30.cash"), sym("NAS100.cash"), sym("EURUSD")]


def make_worker(code: BrokerCode, fake: FakeMT5) -> BrokerWorker:
    path = SETTINGS.terminal_path(code.value)
    adapter = MT5Adapter(fake, path, clock=lambda: fake.now.timestamp())
    return BrokerWorker(code, adapter, SessionLocal, SETTINGS, now=lambda: fake.now)


def exness() -> FakeMT5:
    return FakeMT5()


def rcg() -> FakeMT5:
    return FakeMT5(company="RCG Markets (Pty) Ltd", login=555001, server="RCGMarkets-Demo",
                   currency="ZAR", symbols=list(RCG_SYMBOLS))


def later_tick(w: BrokerWorker, fake: FakeMT5):
    """The next full (slow) cycle: one heartbeat interval later on the simulated clock."""
    fake.now += timedelta(seconds=SETTINGS.worker_heartbeat_s)
    return w.tick()


def count(db, model, *where):
    return db.scalar(select(func.count()).select_from(model).where(*where))


def account_of(db, code_login: int) -> TradingAccount:
    return db.scalar(select(TradingAccount).where(TradingAccount.login == code_login))


def test_first_cycle_registers_account_symbols_and_history(db):
    fake = exness()
    w = make_worker(BrokerCode.EXNESS, fake)
    assert w.tick() is ConnectionStatus.CONNECTED

    acc = account_of(db, 12345678)
    assert acc.mode is AccountMode.DEMO and acc.trading_enabled is False
    assert acc.connection_status is ConnectionStatus.CONNECTED
    assert acc.server_utc_offset_min == 120
    assert acc.terminal_path == SETTINGS.exness_mt5_terminal_path
    assert count(db, AccountSnapshot, AccountSnapshot.account_id == acc.id) == 1

    mapped = {m.instrument.code.value: m for m in db.scalars(select(BrokerSymbol)).all()}
    assert {k: m.symbol for k, m in mapped.items()} == {
        "XAUUSD": "XAUUSDm", "US30": "US30m", "NAS100": "USTECm"}
    assert all(m.mapping_source is MappingSource.DISCOVERED for m in mapped.values())
    assert all(m.trading_enabled is False for m in mapped.values())
    assert mapped["XAUUSD"].volume_step is not None

    for tf in Timeframe:
        assert count(db, Candle, Candle.broker_symbol_id == mapped["XAUUSD"].id,
                     Candle.timeframe == tf) == INITIAL_BARS[tf]


def test_later_cycles_add_only_new_bars(db):
    fake = exness()
    w = make_worker(BrokerCode.EXNESS, fake)
    w.tick()
    m5 = select(func.count()).select_from(Candle).where(Candle.timeframe == Timeframe.M5)
    before = db.scalar(m5)

    fake.now += timedelta(minutes=10)
    w._last_history_sync = None  # force a sync this cycle
    assert w.tick() is ConnectionStatus.CONNECTED
    db.expire_all()
    assert db.scalar(m5) == before + 2 * 3  # 2 new M5 bars x 3 instruments


def test_live_account_is_blocked(db):
    fake = exness()
    fake.demo = False
    w = make_worker(BrokerCode.EXNESS, fake)
    assert w.tick() is ConnectionStatus.BLOCKED
    acc = account_of(db, 12345678)
    assert acc.connection_status is ConnectionStatus.BLOCKED
    assert "REAL-money" in acc.last_error
    assert count(db, BrokerSymbol) == 0 and count(db, Candle) == 0
    assert fake.initialized is False  # terminal released


def test_terminal_of_wrong_broker_is_blocked(db):
    w = make_worker(BrokerCode.RCG, exness())  # RCG path points at an Exness login
    assert w.tick() is ConnectionStatus.BLOCKED
    assert "not RCG Markets" in account_of(db, 12345678).last_error
    assert count(db, Candle) == 0


def test_one_broker_failing_does_not_affect_the_other(db):
    f_rcg, f_ex = rcg(), exness()
    w_rcg, w_ex = make_worker(BrokerCode.RCG, f_rcg), make_worker(BrokerCode.EXNESS, f_ex)

    assert w_rcg.tick() is ConnectionStatus.CONNECTED
    assert w_ex.tick() is ConnectionStatus.CONNECTED

    # Exness terminal loses its server connection mid-session.
    f_ex.terminal_connected = False
    assert w_ex.tick() is ConnectionStatus.DISCONNECTED
    first_delay = w_ex.next_delay_s(ConnectionStatus.DISCONNECTED)
    assert w_rcg.tick() is ConnectionStatus.CONNECTED
    db.expire_all()
    assert account_of(db, 12345678).connection_status is ConnectionStatus.DISCONNECTED
    assert account_of(db, 555001).connection_status is ConnectionStatus.CONNECTED

    # Exness terminal can't even start; RCG keeps heartbeating.
    f_ex.fail_initialize = True
    assert w_ex.tick() is ConnectionStatus.DISCONNECTED
    assert w_ex.next_delay_s(ConnectionStatus.DISCONNECTED) > first_delay  # backing off
    assert w_rcg.tick() is ConnectionStatus.CONNECTED

    # Recovery.
    f_ex.fail_initialize, f_ex.terminal_connected = False, True
    assert w_ex.tick() is ConnectionStatus.CONNECTED
    db.expire_all()
    assert account_of(db, 12345678).connection_status is ConnectionStatus.CONNECTED
    assert account_of(db, 12345678).last_error is None
    actions = db.scalars(select(AuditEvent.action).where(
        AuditEvent.source == "worker:EXNESS", AuditEvent.action.like("connection_%"))).all()
    assert actions == ["connection_connected", "connection_disconnected",
                       "connection_connected"]  # transitions only, no repeats


def test_new_demo_login_retires_the_old_account(db):
    make_worker(BrokerCode.EXNESS, exness()).tick()
    bigger = exness()
    bigger.login = 99887766                         # new demo account with a larger balance
    assert make_worker(BrokerCode.EXNESS, bigger).tick() is ConnectionStatus.CONNECTED
    db.expire_all()
    old, new = account_of(db, 12345678), account_of(db, 99887766)
    assert (old.is_active, old.trading_enabled) == (False, False)
    assert new.is_active and new.connection_status is ConnectionStatus.CONNECTED
    assert count(db, AuditEvent, AuditEvent.action == "account_retired") == 1
    # the new account gets its own symbols and history
    assert count(db, BrokerSymbol, BrokerSymbol.account_id == new.id) == 3
    from app.risk.engine import portfolio_state
    ids = [s["account_id"] for s in portfolio_state(db, bigger.now)["accounts"]]
    assert ids == [new.id]


def test_rcg_and_exness_accounts_never_retire_each_other(db):
    make_worker(BrokerCode.EXNESS, exness()).tick()
    make_worker(BrokerCode.RCG, rcg()).tick()
    db.expire_all()
    assert account_of(db, 12345678).is_active and account_of(db, 555001).is_active


def test_dead_terminal_before_first_login_marks_known_account(db):
    f = exness()
    make_worker(BrokerCode.EXNESS, f).tick()  # account seen once
    f2 = exness()
    f2.fail_initialize = True
    assert make_worker(BrokerCode.EXNESS, f2).tick() is ConnectionStatus.DISCONNECTED
    db.expire_all()
    assert account_of(db, 12345678).connection_status is ConnectionStatus.DISCONNECTED


def test_market_closed_defers_history(db):
    fake = exness()
    fake.tick_lag_s = 40 * 3600
    w = make_worker(BrokerCode.EXNESS, fake)
    assert w.tick() is ConnectionStatus.CONNECTED
    assert count(db, BrokerSymbol) == 3
    assert count(db, Candle) == 0
    w._last_history_sync = None
    w.tick()
    assert count(db, AuditEvent, AuditEvent.action == "server_offset_unknown") == 1


def test_manual_mapping_is_kept_and_validated(db, client):
    fake = exness()
    fake.symbols["NAS100m"] = sym("NAS100m")
    w = make_worker(BrokerCode.EXNESS, fake)
    w.tick()
    acc = account_of(db, 12345678)
    r = client.put(f"/accounts/{acc.id}/symbols/NAS100", json={"symbol": "USTECm"},
                   headers={"X-Operator": "tester"})
    assert r.status_code == 200 and r.json()["mapping_source"] == "manual"

    # Discovery would prefer NAS100m, but the manual choice stays.
    later_tick(w, fake)
    db.expire_all()
    rows = {s["instrument"]: s for s in client.get(f"/accounts/{acc.id}/symbols").json()}
    assert rows["NAS100"]["symbol"] == "USTECm"
    assert rows["NAS100"]["spec_updated_at"] is not None

    # A symbol that doesn't exist: flagged once, not retried every heartbeat.
    client.put(f"/accounts/{acc.id}/symbols/US30", json={"symbol": "DOESNOTEXIST"})
    later_tick(w, fake)
    later_tick(w, fake)
    db.expire_all()
    rows = {s["instrument"]: s for s in client.get(f"/accounts/{acc.id}/symbols").json()}
    assert rows["US30"]["trade_mode"] == 0
    assert count(db, AuditEvent, AuditEvent.action == "symbol_unavailable") == 1

    # Back to discovery.
    assert client.delete(f"/accounts/{acc.id}/symbols/US30").status_code == 204
    later_tick(w, fake)
    db.expire_all()
    rows = {s["instrument"]: s for s in client.get(f"/accounts/{acc.id}/symbols").json()}
    assert rows["US30"]["symbol"] == "US30m" and rows["US30"]["mapping_source"] == "discovered"


def test_api_lists_accounts_and_rejects_duplicate_symbol(db, client):
    make_worker(BrokerCode.EXNESS, exness()).tick()
    accounts = client.get("/accounts").json()
    assert len(accounts) == 1
    a = accounts[0]
    assert (a["broker"], a["mode"], a["connection_status"]) == ("EXNESS", "demo", "connected")
    r = client.put(f"/accounts/{a['id']}/symbols/US30", json={"symbol": "XAUUSDm"})
    assert r.status_code == 409
    assert client.put(f"/accounts/{a['id']}/symbols/US30",
                      json={"symbol": "bad symbol!"}).status_code == 422
    assert client.get("/accounts/999/symbols").status_code == 404


# ---- supervisor: real OS processes -----------------------------------------------------
def test_supervisor_restarts_crashed_worker_without_touching_the_other():
    sup = Supervisor({
        "crashy": [sys.executable, "-c", "import sys; sys.exit(3)"],
        "steady": [sys.executable, "-c", "import time; time.sleep(60)"],
    }, min_backoff=0.2, max_backoff=0.4)
    sup.start()
    steady_pid = sup.children["steady"].proc.pid
    try:
        deadline = time.monotonic() + 10
        while sup.children["crashy"].restarts < 2 and time.monotonic() < deadline:
            time.sleep(0.1)
            sup.poll()
        assert sup.children["crashy"].restarts >= 2
        assert sup.children["crashy"].exits[:2] == [3, 3]
        steady = sup.children["steady"].proc
        assert steady.pid == steady_pid and steady.poll() is None
    finally:
        sup.stop(timeout=5)
    assert sup.children["steady"].proc.poll() is not None
