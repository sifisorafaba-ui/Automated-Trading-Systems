"""Phase 10: forward-test comparison, readiness checklist, alerts and supervisor hooks."""

import json
import sys
import time
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from app.brokers.supervisor import Supervisor
from app.core.config import get_settings
from app.domain import AuditCategory, Severity
from app.services.alerts import AlertMonitor, Notifier, markets_open
from app.services.reporting import audit
from app.validation import forward, readiness

T = pd.Timestamp("2026-12-15 10:00", tz="UTC")       # a Tuesday


def _account(db):
    from app.models import Broker, TradingAccount
    broker = db.query(Broker).first()
    acc = TradingAccount(broker=broker, label="demo", login=555, server="Demo",
                         currency="USD")
    db.add(acc)
    db.commit()
    return acc


def _sig(uid, minutes=0, entry=100.0, stop=99.0, target=103.0, direction="BUY"):
    return {"uid": uid, "symbol": "XAUUSD", "time": str(T + pd.Timedelta(minutes=minutes)),
            "direction": direction, "entry": entry, "stop": stop, "target": target}


# ---- forward test ---------------------------------------------------------------------------
def test_signal_parity_classifies_every_signal():
    beats = pd.DatetimeIndex([T + pd.Timedelta(minutes=m) for m in range(0, 61, 1)])
    live = [_sig("a"), _sig("b", 5, stop=98.0), _sig("c", 10)]
    replay = [_sig("a"), _sig("b", 5), _sig("d", 20), _sig("e", 600)]   # e: worker offline
    p = forward.compare_signals(live, replay, beats, {"XAUUSD": 0.01})
    assert p["matched"] == 1
    assert [d["uid"] for d in p["matched_with_differences"]] == ["b"]
    assert [s["uid"] for s in p["live_only"]] == ["c"]
    assert [s["uid"] for s in p["replay_only_worker_online"]] == ["d"]
    assert p["replay_only_worker_offline"] == 1
    assert p["agreement_pct"] == 25.0


def test_parity_ignores_sub_tick_rounding():
    p = forward.compare_signals([_sig("a", entry=100.0)], [_sig("a", entry=100.004)],
                                pd.DatetimeIndex([T]), {"XAUUSD": 0.01})
    assert p["matched"] == 1 and p["agreement_pct"] == 100.0


def test_consistency_with_backtest_is_cautious():
    ref = {"stats": {"expectancy_r": 0.3, "expectancy_r_ci95": (-0.1, 0.7)}}
    assert "too few" in forward.consistency({"trades": 5, "expectancy_r": 1.0}, ref)
    ok = {"trades": 40, "expectancy_r": 0.2, "expectancy_r_ci95": (-0.2, 0.6)}
    assert "consistent" in forward.consistency(ok, ref)
    bad = {"trades": 40, "expectancy_r": -0.6, "expectancy_r_ci95": (-0.9, -0.3)}
    assert "below" in forward.consistency(bad, ref)
    assert "No backtest" in forward.consistency(ok, None)


def test_forward_report_on_empty_history(db):
    acc = _account(db)
    rep = forward.report(db, acc.id, with_parity=False)
    assert rep["results"]["trades"] == 0 and rep["execution"]["opened"] == 0


# ---- readiness ------------------------------------------------------------------------------
def _project(tmp_path, *, host="127.0.0.1", port='"127.0.0.1:5433:5432"', env="", docs=True,
             backup_age_h=None):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "start_trading.ps1").write_text(f"uvicorn app.main:app --host {host}")
    (tmp_path / "docker-compose.yml").write_text(f"    ports:\n      - {port}\n")
    (tmp_path / ".gitignore").write_text(".env\n")
    (tmp_path / ".env").write_text(env)
    (tmp_path / "tests").mkdir()
    for names in readiness.TESTS.values():
        for fname, tests in names.items():
            p = tmp_path / "tests" / fname
            with p.open("a") as f:
                f.write("".join(f"def {t}(): pass\n" for t in tests))
    if docs:
        (tmp_path / "docs").mkdir()
        (tmp_path / "docs" / "OPERATIONS.md").write_text(
            "emergency stop, backup, restore, alert, recovery, logs")
    if backup_age_h is not None:
        (tmp_path / "backups").mkdir()
        f = tmp_path / "backups" / "trading-1.dump"
        f.write_bytes(b"x" * 2048)
        t = time.time() - backup_age_h * 3600
        import os
        os.utime(f, (t, t))
    return tmp_path


def _status(r, cid):
    return next(c["status"] for c in r["checks"] if c["id"] == cid)


def test_readiness_on_a_fresh_system_is_not_ready(db, tmp_path):
    root = _project(tmp_path, backup_age_h=1)
    r = readiness.evaluate(db, root=root, settings=get_settings())
    assert r["ready_for_controlled_live_use"] is False
    assert _status(r, "live_blocked") == "PASS"
    assert _status(r, "network") == "PASS"
    assert _status(r, "ops_docs") == "PASS"
    assert _status(r, "backups") == "PASS"
    assert _status(r, "isolation") == "PASS"
    assert _status(r, "forward") == "PENDING"           # never switched on
    assert _status(r, "news") == "FAIL"                 # empty calendar is a real gap
    assert "Passing does not enable live trading" in r["note"]


def test_readiness_flags_exposure_and_stored_passwords(db, tmp_path):
    root = _project(tmp_path, host="0.0.0.0", port='"5433:5432"', env="MT5_PASSWORD=hunter22\n",
                    docs=False, backup_age_h=100)
    r = readiness.evaluate(db, root=root, settings=get_settings())
    assert _status(r, "network") == "FAIL"
    assert _status(r, "secrets") == "FAIL"
    assert _status(r, "ops_docs") == "FAIL"
    assert _status(r, "backups") == "WARN"


def test_readiness_fails_when_live_trading_is_allowed(db, tmp_path):
    s = get_settings().model_copy(update={"live_trading_allowed": True})
    r = readiness.evaluate(db, root=_project(tmp_path), settings=s)
    assert _status(r, "live_blocked") == "FAIL"


def test_readiness_api(client):
    r = client.get("/validation/readiness")
    assert r.status_code == 200 and "checks" in r.json()


# ---- alerts ---------------------------------------------------------------------------------
class FakeResp:
    def close(self):
        pass


def _notifier(tmp_path, posts, **kw):
    s = get_settings().model_copy(update={"log_dir": str(tmp_path), **kw})
    return Notifier(s, post=lambda req, timeout: posts.append(json.loads(req.data)) or FakeResp(),
                    spawn=lambda *a, **k: posts.append("desktop"))


def test_notifier_writes_log_and_posts_webhook(tmp_path):
    posts = []
    _notifier(tmp_path, posts, alert_webhook_url="https://example.invalid/hook").send("T", "msg")
    assert "T: msg" in (tmp_path / "alerts.log").read_text()
    assert posts == [{"text": "[Trading] T: msg"}]


def test_notifier_survives_a_failing_webhook(tmp_path):
    s = get_settings().model_copy(update={"log_dir": str(tmp_path),
                                          "alert_webhook_url": "https://example.invalid/hook"})

    def boom(*a, **k):
        raise OSError("down")
    Notifier(s, post=boom).send("T", "still logged")
    assert "still logged" in (tmp_path / "alerts.log").read_text()


def test_alert_monitor_critical_events_dedupe_and_db_outage(db, tmp_path):
    from app.db.session import SessionLocal
    posts = []
    mon = AlertMonitor(_notifier(tmp_path, posts, alert_webhook_url="https://x.invalid"),
                       SessionLocal, state_path=tmp_path / "state.json")
    sat = datetime(2026, 12, 19, 12, tzinfo=UTC)         # Saturday: no heartbeat alerts
    mon.tick(sat)                                         # baseline: old events not replayed
    for _ in range(2):
        audit(db, AuditCategory.EXECUTION, "test", "emergency_close", "trade 7 closed",
              Severity.CRITICAL)
    audit(db, AuditCategory.EXECUTION, "test", "info_thing", "fine", Severity.INFO)
    db.commit()
    mon.tick(sat)
    assert [p["text"] for p in posts] == ["[Trading] CRITICAL emergency_close: trade 7 closed"]

    def broken():
        raise ConnectionError("db down")
    mon.session_factory = broken
    mon.tick(sat)
    mon.tick(sat)
    mon.session_factory = SessionLocal
    mon.tick(sat)
    texts = [p["text"] for p in posts]
    assert sum("Database unreachable" in t for t in texts) == 1 and "Database back" in texts[-1]


def test_alert_monitor_silent_account_while_markets_open(db, tmp_path):
    from app.db.session import SessionLocal
    from app.models import AccountSnapshot
    acc = _account(db)
    posts = []
    mon = AlertMonitor(_notifier(tmp_path, posts, alert_webhook_url="https://x.invalid"),
                       SessionLocal, state_path=tmp_path / "state.json")
    tue = datetime(2026, 12, 15, 10, tzinfo=UTC)
    mon.tick(tue - timedelta(minutes=10))                # supervisor started 10 min earlier
    mon.tick(tue - timedelta(minutes=8))
    assert not any("silent" in p["text"] for p in posts)    # still inside the startup grace
    mon.tick(tue)
    assert sum("silent" in p["text"] for p in posts) >= 1
    n = len(posts)
    db.add(AccountSnapshot(account_id=acc.id, balance=1, equity=1, margin=0, margin_free=1,
                           profit=0, taken_at=tue - timedelta(minutes=1)))
    db.commit()
    mon.tick(tue)
    assert any("back" in p["text"] for p in posts[n:])


def test_market_hours():
    assert not markets_open(datetime(2026, 12, 19, 12, tzinfo=UTC))      # Saturday
    assert markets_open(datetime(2026, 12, 15, 3, tzinfo=UTC))           # Tuesday night
    assert not markets_open(datetime(2026, 12, 18, 22, tzinfo=UTC))      # Friday after close


def test_supervisor_reports_exits_and_ticks():
    exits, ticks = [], []
    sup = Supervisor({"crashy": [sys.executable, "-c", "import sys; sys.exit(4)"]},
                     min_backoff=0.2, max_backoff=0.4, on_exit=lambda n, c: exits.append((n, c)),
                     on_tick=lambda: ticks.append(1), tick_every=0.0)
    sup.start()
    try:
        deadline = time.monotonic() + 10
        while not exits and time.monotonic() < deadline:
            time.sleep(0.1)
            sup.poll()
    finally:
        sup.stop(timeout=5)
    assert exits[0] == ("crashy", 4) and ticks


# ---- Phase 7: start mark, continuity, edge ------------------------------------------------------
def test_forward_test_starts_at_the_newest_mark(db):
    from app.services import controls
    controls._audit(db, "auto_trading_enabled", "on", "op")
    db.commit()
    first = forward.go_live_time(db)
    assert first is not None
    started = forward.start_test(db, "moved to the new PC")
    got = forward.go_live_time(db)
    assert got.replace(tzinfo=UTC) == started and started.replace(tzinfo=None) != first
    again = forward.start_test(db, "new settings")
    assert forward.go_live_time(db).replace(tzinfo=UTC) == again


def test_continuity_counts_only_open_market_time(db):
    from app.models import AccountSnapshot
    from app.services import controls
    acc = _account(db)
    start = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)             # a Wednesday
    for m in [*range(0, 60), *range(120, 241)]:                  # off from 11:00 to 12:00
        db.add(AccountSnapshot(account_id=acc.id, taken_at=start + timedelta(minutes=m),
                               balance=1, equity=1, margin=0, margin_free=1, profit=0))
    db.commit()
    c = forward.continuity(db, acc.id, start, start + timedelta(hours=4))
    assert c["market_hours"] == 4 and c["gaps"] == 1
    assert c["coverage_pct"] == pytest.approx(75, abs=1)
    sat = datetime(2026, 12, 12, 1, 0, tzinfo=UTC)
    assert forward.continuity(db, acc.id, sat, sat + timedelta(hours=5))["coverage_pct"] is None
    controls.emergency_stop(db, "op", "drill")
    now = datetime.now(UTC)
    c = forward.continuity(db, acc.id, now - timedelta(minutes=5), now + timedelta(minutes=1))
    assert any("emergency_stop" in a for a in c["operator_actions"])


def test_readiness_needs_an_edge_not_only_working_software(db, tmp_path, monkeypatch):
    import dataclasses

    from app.strategies import registry
    r = readiness.evaluate(db, root=_project(tmp_path), settings=get_settings())
    assert _status(r, "edge") == "FAIL" and not r["ready_for_controlled_live_use"]
    assert _status(r, "failures") == "PASS" and _status(r, "once") == "PASS"
    s = registry.STRATEGIES["mtf_price_action"]
    monkeypatch.setitem(registry.STRATEGIES, s.name, dataclasses.replace(s, edge_shown=True))
    assert readiness.check_edge().status == "PASS"


def test_every_test_named_as_evidence_exists():
    for key in readiness.TESTS:
        ok, ev = readiness.tests_present(key)
        assert ok, ev
