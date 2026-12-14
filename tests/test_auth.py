import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api import auth as auth_api
from app.auth.security import hash_password, make_token, read_token, verify_password
from app.core.config import Settings, get_settings
from app.models import AuditEvent, User

ON = Settings(_env_file=None, auth_enabled=True, secret_key="unit-test-key")


@pytest.fixture()
def secured(db):
    from app.main import app
    db.add_all([User(username="op", password_hash=hash_password("operator-pass-1"),
                     role="operator"),
                User(username="view", password_hash=hash_password("viewer-pass-1"),
                     role="viewer")])
    db.commit()
    auth_api._failures.clear()
    app.dependency_overrides[get_settings] = lambda: ON
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def login(c, user, pw):
    return c.post("/auth/login", json={"username": user, "password": pw})


# ---- primitives --------------------------------------------------------------------------
def test_password_hashing():
    h = hash_password("correct horse 1")
    assert h.startswith("scrypt$") and "correct" not in h
    assert verify_password("correct horse 1", h) and not verify_password("wrong", h)
    assert hash_password("correct horse 1") != h            # salted
    with pytest.raises(ValueError, match="at least"):
        hash_password("short")


def test_tokens_are_signed_and_expire():
    t = make_token(b"k", "op", "operator", 1)
    assert read_token(b"k", t)["sub"] == "op"
    assert read_token(b"other", t) is None                  # wrong key
    body, sig = t.split(".")
    assert read_token(b"k", body[:-2] + "AA." + sig) is None   # tampered
    assert read_token(b"k", t, now=time.time() + 7200) is None  # expired


# ---- API ---------------------------------------------------------------------------------
def test_everything_but_health_needs_login(secured):
    assert secured.get("/health").status_code == 200
    for path in ("/controls", "/accounts", "/signals", "/risk/status", "/news/upcoming",
                 "/dashboard/overview", "/trades", "/system/status", "/audit", "/auth/me"):
        assert secured.get(path).status_code == 401, path


def test_viewer_can_read_but_not_change(secured, db):
    assert login(secured, "view", "viewer-pass-1").status_code == 200
    assert secured.get("/dashboard/overview").status_code == 200
    assert secured.get("/auth/me").json() == {"username": "view", "role": "viewer",
                                              "auth_enabled": True}
    for method, path, body in (("post", "/controls/disable", None),
                               ("post", "/controls/emergency-stop", {"reason": "x"}),
                               ("put", "/risk/limits", {"max_spread_points": 5}),
                               ("post", "/news/events", [])):
        r = getattr(secured, method)(path, json=body)
        assert r.status_code == 403, path


def test_operator_actions_are_audited_by_username(secured, db):
    assert login(secured, "op", "operator-pass-1").json()["role"] == "operator"
    assert secured.post("/controls/emergency-stop", json={"reason": "test"}).status_code == 200
    ev = db.scalar(select(AuditEvent).where(AuditEvent.action == "emergency_stop"))
    assert ev.actor == "op"
    secured.post("/auth/logout")
    assert secured.get("/controls").status_code == 401


def test_bearer_token_for_scripts(secured):
    token = login(secured, "op", "operator-pass-1").json()["token"]
    secured.cookies.clear()
    r = secured.get("/controls", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200


def test_wrong_password_and_lockout(secured, db):
    for _ in range(5):
        assert login(secured, "op", "nope-nope-nope").status_code == 401
    assert login(secured, "op", "operator-pass-1").status_code == 429   # locked
    assert db.scalar(select(AuditEvent).where(AuditEvent.action == "login_failed"))


def test_disabled_user_is_cut_off_immediately(secured, db):
    login(secured, "op", "operator-pass-1")
    assert secured.get("/controls").status_code == 200
    db.scalar(select(User).where(User.username == "op")).is_active = False
    db.commit()
    assert secured.get("/controls").status_code == 401


def test_session_cookie_is_httponly_strict(secured):
    r = login(secured, "op", "operator-pass-1")
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie


def test_users_cli(db, monkeypatch, capsys):
    from app.auth import users
    pw = iter(["a-long-password", "a-long-password"])
    monkeypatch.setattr(users.getpass, "getpass", lambda prompt: next(pw))
    assert users.main(["add", "sifiso", "--role", "operator"]) == 0
    u = db.scalar(select(User).where(User.username == "sifiso"))
    assert u.role == "operator" and verify_password("a-long-password", u.password_hash)
    assert users.main(["disable", "sifiso"]) == 0
    db.expire_all()
    assert db.scalar(select(User).where(User.username == "sifiso")).is_active is False
