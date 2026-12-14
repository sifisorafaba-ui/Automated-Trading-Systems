from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.brokers.interfaces import BrokerError, OrderPlacementDisabled
from app.brokers.mt5_adapter import MT5Adapter, TerminalNotRunning
from app.brokers.symbols import discover, rank
from app.domain import CanonicalInstrument as CI
from app.domain import Direction, Timeframe
from tests.fake_mt5 import FakeBroker, FakeMT5, sym


def adapter(fake: FakeMT5) -> MT5Adapter:
    return MT5Adapter(fake, "C:/fake/terminal64.exe", clock=lambda: fake.now.timestamp())


def specs(*infos):
    return [MT5Adapter._spec(i) for i in infos]


# ---- symbol discovery ----------------------------------------------------------------
@pytest.mark.parametrize("names,expected", [
    (["XAUUSDm", "US30m", "USTECm", "EURUSDm"], {CI.XAUUSD: "XAUUSDm", CI.US30: "US30m",
                                                 CI.NAS100: "USTECm"}),
    (["XAUUSD", "US30.cash", "NAS100.cash"], {CI.XAUUSD: "XAUUSD", CI.US30: "US30.cash",
                                              CI.NAS100: "NAS100.cash"}),
    (["GOLD", "DJ30", "US100"], {CI.XAUUSD: "GOLD", CI.US30: "DJ30", CI.NAS100: "US100"}),
    (["XAUUSD", "XAUUSD.pro", "WS30", "US30"], {CI.XAUUSD: "XAUUSD", CI.US30: "US30"}),
    (["NAS100", "USTEC"], {CI.NAS100: "NAS100"}),
])
def test_discovery_picks_broker_symbol(names, expected):
    available = specs(*(sym(n) for n in names))
    for inst, want in expected.items():
        assert discover(inst, available).spec.symbol == want


def test_discovery_skips_futures_disabled_and_non_usd():
    available = specs(sym("US30_Z25"), sym("US30H26"), sym("US30.cash", trade_mode=0),
                      sym("GOLD", profit="EUR"), sym("XAUUSD300"), sym("NAS100FUT"))
    assert rank(CI.US30, available) == []
    assert rank(CI.XAUUSD, available) == []
    assert rank(CI.NAS100, available) == []


def test_discovery_prefers_fully_tradable():
    available = specs(sym("US30", trade_mode=3), sym("US30.cash", trade_mode=4))
    assert discover(CI.US30, available).spec.symbol == "US30.cash"


# ---- adapter -------------------------------------------------------------------------
def test_connect_reads_demo_account():
    fake = FakeMT5()
    snap = adapter(fake).connect()
    assert (snap.login, snap.company, snap.is_demo) == (12345678, "Exness Technologies Ltd", True)
    assert snap.equity == Decimal("10012.5")
    assert snap.terminal_build == 4755


def test_does_not_launch_a_closed_terminal(monkeypatch):
    monkeypatch.setattr("app.brokers.mt5_adapter.terminal_running", lambda path: False)
    fake = FakeMT5()
    with pytest.raises(TerminalNotRunning, match="not open"):
        adapter(fake).connect()
    assert "initialize" not in fake.calls           # never asked MT5 to start it
    opt_in = MT5Adapter(fake, "x", auto_launch=True)
    assert opt_in.connect().login == 12345678       # only when MT5_AUTO_LAUNCH=true


def test_terminal_running_matches_the_exact_path(monkeypatch):
    import app.brokers.mt5_adapter as m
    monkeypatch.undo()                # restore the real check (conftest stubs it for tests)

    class P:
        def __init__(self, exe):
            self.info = {"name": "terminal64.exe", "exe": exe}
    monkeypatch.setattr(m.psutil, "process_iter", lambda attrs: [
        P(r"C:\Program Files\MetaTrader 5 EXNESS\terminal64.exe"), P(None)])
    assert m.terminal_running(r"c:\program files\metatrader 5 exness\terminal64.exe")
    assert not m.terminal_running(r"C:\Program Files\MetaTrader 5\terminal64.exe")


def test_worker_reports_a_closed_terminal(db, monkeypatch):
    from app.brokers.worker import BrokerWorker
    from app.core.config import Settings
    from app.db.session import SessionLocal
    from app.domain import BrokerCode, ConnectionStatus
    monkeypatch.setattr("app.brokers.mt5_adapter.terminal_running", lambda path: False)
    s = Settings(_env_file=None, exness_mt5_terminal_path="C:/MT5/Exness/terminal64.exe")
    fake = FakeMT5()
    w = BrokerWorker(BrokerCode.EXNESS, MT5Adapter(fake, s.exness_mt5_terminal_path),
                     SessionLocal, s, now=lambda: fake.now)
    assert w.tick() is ConnectionStatus.DISCONNECTED
    assert w.next_delay_s(ConnectionStatus.DISCONNECTED) <= 60
    assert "initialize" not in fake.calls


def test_connect_failures_raise():
    fake = FakeMT5()
    fake.fail_initialize = True
    with pytest.raises(BrokerError, match="initialize failed"):
        adapter(fake).connect()
    fake = FakeMT5()
    fake.logged_in = False
    with pytest.raises(BrokerError, match="not logged in"):
        adapter(fake).connect()


def test_closed_terminal_reported_as_lost_contact():
    fake = FakeMT5()
    a = adapter(fake)
    a.connect()
    fake.initialized = False  # terminal closed under us
    fake.last_error = lambda: (-10001, "IPC send failed")
    with pytest.raises(BrokerError, match="lost contact with the MT5 terminal"):
        a.account()


@pytest.mark.parametrize("offset", [0, 120, 180, -300, 330])
def test_server_offset_measured_from_fresh_tick(offset):
    fake = FakeMT5(server_offset_min=offset)
    a = adapter(fake)
    a.connect()
    assert a.server_utc_offset_min(["XAUUSDm"]) == offset


def test_server_offset_unknown_when_market_closed():
    fake = FakeMT5()
    fake.tick_lag_s = 40 * 3600  # last tick Friday evening, now Sunday
    a = adapter(fake)
    a.connect()
    assert a.server_utc_offset_min(["XAUUSDm"]) is None


def test_bars_are_completed_and_in_utc():
    fake = FakeMT5(server_offset_min=120, now=datetime(2026, 12, 9, 14, 7, 30, tzinfo=UTC))
    a = adapter(fake)
    a.connect()
    bars = a.bars("XAUUSDm", Timeframe.M5, 3, server_offset_min=120)
    # Forming bar (14:05 UTC) excluded; last completed is 14:00 UTC.
    assert [b.open_time for b in bars] == [
        datetime(2026, 12, 9, 13, 50, tzinfo=UTC),
        datetime(2026, 12, 9, 13, 55, tzinfo=UTC),
        datetime(2026, 12, 9, 14, 0, tzinfo=UTC),
    ]
    h1 = a.bars("XAUUSDm", Timeframe.H1, 1, server_offset_min=120)
    assert h1[0].open_time == datetime(2026, 12, 9, 13, 0, tzinfo=UTC)
    assert h1[0].high >= h1[0].low


def test_symbol_spec_adds_to_market_watch():
    fake = FakeMT5()
    a = adapter(fake)
    a.connect()
    assert fake.symbols["US30m"].visible is False
    spec = a.symbol_spec("US30m")
    assert fake.symbols["US30m"].visible is True
    assert spec.volume_step == Decimal("0.01") and spec.contract_size == Decimal("100.0")
    with pytest.raises(BrokerError, match="not found"):
        a.symbol_spec("NOPE")


def test_calculators_are_available():
    fake = FakeMT5()
    a = adapter(fake)
    a.connect()
    loss = a.calc_profit("XAUUSDm", Direction.BUY, Decimal("0.10"), Decimal("2650"),
                         Decimal("2640"))
    assert loss == Decimal("-100.0")
    assert a.calc_margin("XAUUSDm", Direction.BUY, Decimal("0.10"), Decimal("2650")) > 0


def _order(sl=Decimal("2640")):
    from app.brokers.interfaces import OrderRequest
    return OrderRequest("XAUUSDm", Direction.BUY, Decimal("0.1"), Decimal("2650.40"), sl,
                        Decimal("2680"), 30, 515001, "ats:1")


def test_orders_refused_on_a_live_account():
    fake = FakeBroker()
    fake.demo = False
    a = adapter(fake)
    a.connect()
    for call in (lambda: a.send_order(_order()), lambda: a.check_order(_order()),
                 lambda: a.modify_protection(1, Decimal(1), None),
                 lambda: a.close_position(1)):
        with pytest.raises(OrderPlacementDisabled, match="not a demo account"):
            call()
    assert "order_send" not in fake.calls
    live_ok = MT5Adapter(fake, "x", allow_live_orders=True)
    assert live_ok.send_order(_order()).accepted      # only with LIVE_TRADING_ALLOWED


def test_float_noise_from_mt5_is_removed():
    from app.brokers.mt5_adapter import _d
    assert _d(3694.4069999999997) == Decimal("3694.407")
    assert _d(0.1 + 0.2) == Decimal("0.3")


def test_never_sends_an_order_without_a_stop():
    a = adapter(FakeBroker())
    a.connect()
    with pytest.raises(OrderPlacementDisabled, match="without a stop-loss"):
        a.send_order(_order(sl=None))
    with pytest.raises(OrderPlacementDisabled, match="remove a stop-loss"):
        a.modify_protection(1, None, None)


def test_order_request_carries_stop_target_magic_and_comment():
    fake = FakeBroker()
    a = adapter(fake)
    a.connect()
    res = a.send_order(_order())
    assert res.accepted and res.order_ticket
    req = fake.sent[-1]
    assert (req["sl"], req["tp"], req["magic"], req["comment"]) == (2640.0, 2680.0, 515001,
                                                                     "ats:1")
    pos = a.find_position("XAUUSDm", res.order_ticket, None)
    assert pos.stop_loss == Decimal("2640.0")


def test_bar_time_advances_with_clock():
    fake = FakeMT5()
    a = adapter(fake)
    a.connect()
    first = a.bars("XAUUSDm", Timeframe.M5, 1, 120)[0].open_time
    fake.now += timedelta(minutes=5)
    assert a.bars("XAUUSDm", Timeframe.M5, 1, 120)[0].open_time == first + timedelta(minutes=5)
