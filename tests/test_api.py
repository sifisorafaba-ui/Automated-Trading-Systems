from sqlalchemy import select

from app.domain import AuditCategory
from app.models import AuditEvent


def test_health_reports_trading_disabled(client):
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "healthy"
    assert body["database"] == "ok"
    assert body["trading_enabled"] is False
    assert body["trading_mode"] == "demo"


def test_controls_default_off(client):
    body = client.get("/controls").json()
    assert body["auto_trading_enabled"] is False
    assert body["emergency_stop_active"] is False
    assert body["mode"] == "demo"
    assert body["execution_engine_ready"] is True
    assert body["close_all_requested"] is False


def test_enable_needs_the_env_key_too(client, db):
    r = client.post("/controls/enable", headers={"X-Operator": "tester"})
    assert r.status_code == 409
    assert "TRADING_ENABLED" in r.json()["detail"]
    assert client.get("/controls").json()["auto_trading_enabled"] is False
    refused = db.scalars(select(AuditEvent).where(AuditEvent.action == "enable_refused")).all()
    assert len(refused) == 1 and refused[0].actor == "tester"


def test_emergency_stop_blocks_and_is_audited(client, db):
    r = client.post("/controls/emergency-stop", json={"reason": "manual test"})
    assert r.status_code == 200
    body = r.json()
    assert body["emergency_stop_active"] is True
    assert body["auto_trading_enabled"] is False

    reset = client.post("/controls/emergency-stop/reset").json()
    assert reset["emergency_stop_active"] is False
    assert reset["auto_trading_enabled"] is False  # must be re-enabled explicitly

    actions = db.scalars(
        select(AuditEvent.action).where(AuditEvent.category == AuditCategory.CONTROL)
    ).all()
    assert actions == ["emergency_stop", "emergency_stop_reset"]


def test_live_mode_refused_by_default(client):
    r = client.post("/controls/mode", json={"mode": "live"})
    assert r.status_code == 409
    assert client.get("/controls").json()["mode"] == "demo"
