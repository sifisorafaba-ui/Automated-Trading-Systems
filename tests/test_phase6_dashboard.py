"""Phase 6: strategy switches, plain-language diagnostics, comparison and speed figures, and that
emergency stop, disable and close-all still work and still win."""
# ruff: noqa: F811  (the `world` fixture is imported)

from datetime import timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import delete, select, update

from app.api.strategies import slippage_r
from app.domain import AccountMode, Direction, SignalStatus, TradeStatus
from app.models import (
    AuditEvent,
    BrokerSymbol,
    LiveStatus,
    StrategyControl,
    StrategySetting,
    Trade,
)
from app.services import controls, explain
from app.strategies.registry import STRATEGIES
from tests.test_execution import ON, audits, execute, monitor, world  # noqa: F401
from tests.test_risk_engine import signal

STRICT = "mtf_price_action"


def entries(fake):
    return [r for r in fake.sent if r["action"] == 1 and "position" not in r]


def switch(client, enabled, name=STRICT, reason=None):
    return client.put(f"/strategies/{name}/trading", json={"enabled": enabled, "reason": reason})


# ---- strategy switches ---------------------------------------------------------------------
def test_switch_stops_and_restarts_new_trades_and_is_audited(db, client, world):
    db.commit()
    assert switch(client, False, reason="testing").status_code == 200
    out = execute(db, world, signal(db, world))
    assert out.status == "rejected" and f"strategy {STRICT} is switched off" in out.message
    assert entries(world["fake"]) == []
    db.commit()
    assert switch(client, True).json()["enabled"] is True
    assert execute(db, world, signal(db, world)).status == "open"
    ev = db.scalar(select(AuditEvent).where(AuditEvent.action == "strategy_trading_off"))
    assert ev.actor and ev.details["was"] is True and ev.details["now"] is False
    assert "testing" in ev.message and audits(db, "strategy_trading_on") == 1


def test_switching_off_keeps_open_trades_protected(db, client, world):
    t = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    db.commit()
    switch(client, False)
    f, tk = world["fake"], t.broker_position_ticket
    f.open_positions[tk] = f.open_positions[tk]._replace(sl=0.0)
    assert monitor(db, world)["protected"] == 1 and f.open_positions[tk].sl == 2640.0


def test_switch_pressed_while_an_order_is_prepared(db, world):
    f, check = world["fake"], world["fake"].order_check

    def off_then_check(req):
        db.execute(update(StrategyControl).values(trading_enabled=False))
        return check(req)
    f.order_check = off_then_check
    out = execute(db, world, signal(db, world))
    assert out.status == "rejected" and entries(f) == []


def test_a_strategy_without_a_switch_is_off(db, world):
    db.execute(delete(StrategyControl))
    assert "switched off" in execute(db, world, signal(db, world)).message


@pytest.mark.parametrize("name,words", [("early_entry", "failed its test"),
                                        ("made_up", "unknown strategy")])
def test_untested_strategies_cannot_be_enabled(db, client, world, name, words):
    db.commit()
    r = switch(client, True, name)
    assert r.status_code == 409 and words in r.json()["detail"]
    db.expire_all()
    assert db.get(StrategyControl, name) is None


def test_failed_strategy_cannot_trade_even_if_the_row_is_forced_on(db, world):
    row = StrategySetting(name="early_entry", version=1, parameters={}, trade_management={})
    db.add_all([row, StrategyControl(name="early_entry", trading_enabled=True)])
    db.flush()
    sig = signal(db, world)
    sig.strategy_setting_id = row.id
    out = execute(db, world, sig)
    assert out.status == "rejected" and "may not trade" in out.message
    assert entries(world["fake"]) == []


# ---- the global controls still win ------------------------------------------------------------
@pytest.mark.parametrize("stop", ["emergency_stop", "disable"])
def test_strategy_switch_never_overrides_the_global_controls(db, client, world, stop):
    db.commit()
    if stop == "disable":
        client.post("/controls/disable")
    else:
        client.post("/controls/emergency-stop", json={"reason": "test"})
    assert switch(client, True).status_code == 200
    db.expire_all()
    ctl = controls.get_controls(db)
    assert not ctl.auto_trading_enabled
    assert ctl.emergency_stop_active is (stop == "emergency_stop")
    out = execute(db, world, signal(db, world))
    assert out.status == "rejected" and "controls" in out.message
    assert entries(world["fake"]) == []


def test_close_all_from_the_dashboard_closes_everything_and_stops_trading(db, client, world):
    a = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    b = db.get(Trade, execute(db, world, signal(db, world, "US30m")).trade_id)
    db.commit()
    switch(client, False)                                  # an off switch must not block it
    r = client.post("/controls/close-all", json={"reason": "test"}).json()
    assert r["close_all_requested"] and r["emergency_stop_active"]
    db.expire_all()
    monitor(db, world)
    assert not world["fake"].open_positions
    monitor(db, world)
    assert {a.status, b.status} == {TradeStatus.CLOSED} and a.close_reason == "close_all"
    db.commit()
    r = client.post("/controls/emergency-stop/reset").json()
    assert not r["emergency_stop_active"] and not r["auto_trading_enabled"]


def test_emergency_stop_reset_does_not_switch_trading_back_on(db, client, world):
    db.commit()
    client.post("/controls/emergency-stop", json={"reason": "x"})
    client.post("/controls/emergency-stop/reset")
    db.expire_all()
    assert execute(db, world, signal(db, world)).status == "rejected"


# ---- strategies side by side ------------------------------------------------------------------
def test_strategies_are_reported_separately(db, client, world):
    f = world["fake"]
    f.fill_slippage = 1.04                                 # 0.1 of the 10.40 risk
    t = db.get(Trade, execute(db, world, signal(db, world)).trade_id)
    assert slippage_r(t) == pytest.approx(0.1)
    f.close(t.broker_position_ticket, 2640.0)
    monitor(db, world)
    sig = signal(db, world)
    sig.status = SignalStatus.REJECTED
    sig.rejection_reason = "target_blocked: nearest swing zone leaves 0.36R, need 2.0R"
    db.commit()
    by = {s["name"]: s for s in client.get("/strategies").json()["strategies"]}
    strict, early = by[STRICT], by["early_entry"]
    assert strict["enabled"] and strict["rules_version"] == "mtf-1.0"
    assert strict["settings_version"] == 1 and len(strict["settings_hash"]) == 8
    assert strict["signals"] == {"total": 2, "executed": 1, "rejected": 1}
    assert strict["not_traded"] == [{"reason": "Too little room to the target", "count": 1}]
    p = strict["performance"]
    assert p["trades"] == 1 and p["losses"] == 1 and p["max_drawdown_r"] > 1
    assert p["avg_slippage_r"] == pytest.approx(0.1)
    assert not early["enabled"] and not early["tradable"] and "failed" in early["why_not"]
    assert early["signals"]["total"] == 0 and early["performance"]["trades"] == 0


def test_slippage_sign_is_the_same_for_a_sell(db, world):
    world["fake"].fill_slippage = 1.0
    sig = signal(db, world, direction=Direction.SELL, entry="2650.10", stop="2660", tp="2620")
    t = db.get(Trade, execute(db, world, sig).trade_id)
    assert t.fill_price < t.requested_price and slippage_r(t) > 0


def test_signals_show_their_strategy_and_a_plain_reason(db, client, world):
    sig = signal(db, world)
    sig.status = SignalStatus.REJECTED
    sig.rejection_reason = "stop_too_wide: 2.74 x H1 ATR > 2.0"
    db.commit()
    s = client.get("/signals", params={"status": "rejected"}).json()[0]
    assert s["strategy"] == STRICT and "too wide" in s["why"]
    assert client.get("/signals", params={"status": "superseded"}).json() == []


# ---- diagnostics ------------------------------------------------------------------------------
def test_worker_publishes_what_it_sees(db, client, world):
    d = client.get("/dashboard/diagnostics").json()
    gold = next(m for m in d["markets"] if m["symbol"] == "XAUUSDm")
    assert gold["bid"] == 2650.10 and gold["last_bar"] and gold["last_analysis"]
    assert gold["decision"]["text"] and gold["decision"]["state"] in (
        "waiting", "prepared", "rejected", "confirmed", "blocked")
    assert gold["analysis_behind"] is False
    n = db.scalar(select(BrokerSymbol.id).limit(1))
    assert db.get(LiveStatus, f"symbol:{n}") is not None


def test_diagnostics_names_every_stop(db, client, world):
    controls.emergency_stop(db, "tester", "x")
    db.execute(update(StrategyControl).values(trading_enabled=False))
    db.execute(update(BrokerSymbol).values(trading_enabled=False))
    db.commit()
    d = client.get("/dashboard/diagnostics").json()
    assert "Emergency stop is active" in d["stops"]
    assert "The strategy is switched off" in d["stops"]
    assert all("Trading is off for this market" in m["stops"] for m in d["markets"])
    # the simulated clock is days behind the real one: the worker looks silent
    assert all(any("not connected" in s for s in m["stops"]) for m in d["markets"])


def test_publishing_can_fail_without_disturbing_the_worker(db, world, monkeypatch):
    w = world["worker"]

    def boom(*a, **k):
        raise RuntimeError("no disk")
    db.commit()
    monkeypatch.setattr(w.market.metrics, "summary", boom)
    world["fake"].now += timedelta(seconds=w.settings.worker_heartbeat_s)
    assert w.tick().value == "connected"


@pytest.mark.parametrize("outcome,details,state,words", [
    ("htf_not_aligned", {"htf": {"d1": "bullish", "h4": "ranging", "h1": "bullish"}}, "waiting",
     "D1 bullish, H4 ranging, H1 bullish"),
    ("no_m15_setup", {"direction": "SELL"}, "waiting", "all point down"),
    ("waiting_for_m5_trigger", {"direction": "BUY", "setup": {"type": "bos_retest"},
                                "m5_close_beyond_ema20": False}, "prepared", "EMA20"),
    ("stale_data", {"stale": ["M15"]}, "blocked", "M15"),
    ("signal_rejected", {"rejection": "target_blocked: nearest session_asia_low zone leaves "
                                      "-0.05R, need 2.0R"}, "rejected", "right in the way"),
    ("something_new", {}, "waiting", "something new")])
def test_decisions_in_plain_words(outcome, details, state, words):
    d = explain.decision(outcome, details)
    assert d["state"] == state and words in d["text"]


def test_every_risk_check_has_a_plain_name():
    from app.risk.engine import GATE_ORDER
    labels = {explain.category(f"risk: {g}: x") for g in GATE_ORDER if g != "arbitration"}
    assert "risk" not in labels and len(labels) == len(GATE_ORDER) - 1
    assert explain.rejection("superseded: setup already used by trade 3") == \
        "Setup already traded: setup already used by trade 3"
    assert "odd code" in explain.rejection("odd code: 7")


# ---- speed and configuration --------------------------------------------------------------------
def test_order_speed_is_split_into_steps(db, client, world):
    execute(db, world, signal(db, world))
    db.commit()
    w = client.get("/dashboard/latency").json()["workers"][0]
    assert w["orders"]["n"] == 1 and w["orders"]["local_ms"]["p50"] is not None
    assert [s["stage"] for s in w["orders"]["stages"]] == [
        "duplicate_check", "risk", "save", "broker_check", "last_look", "send",
        "find_position", "verify_stop"]
    assert all(s["n"] == 1 and s["p99"] is not None for s in w["orders"]["stages"])
    assert "decide_s" in w["market"]


def test_configuration_shows_versions_and_no_secrets(db, client, world):
    r = client.get("/system/config")
    c = r.json()
    assert c["risk_limits"]["version"] == 1 and c["settings"]["live_trading_allowed"] is False
    text = r.text.lower()
    assert not any(w in text for w in ("password", "postgres", "sqlite", "secret", "terminal_path",
                                       "webhook"))


def test_defaults(db):
    assert db.get(StrategyControl, STRICT).trading_enabled
    assert controls.get_controls(db).mode is AccountMode.DEMO
    assert [s.name for s in STRATEGIES.values() if s.tradable] == [STRICT]
    assert not controls.get_controls(db).auto_trading_enabled and ON.trading_enabled and D(1)


def test_start_up_delay_is_not_counted_as_decision_speed(world):
    w = world["worker"]
    w.settings = w.settings.model_copy(update={"worker_settle_s": 120})
    w._connected_at = start = world["fake"].now.replace(minute=7, second=30)
    bar = start.replace(minute=0, second=0)                # closed at :05, before connecting
    assert not w._timely(bar, 160.0)
    assert not w._timely(bar.replace(minute=0), 400.0)
    assert w._timely(bar.replace(minute=5), 2.5)           # closes at :10, after settling
