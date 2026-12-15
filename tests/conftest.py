"""Unit tests run against a throwaway SQLite file so they need neither Docker nor PostgreSQL.
PostgreSQL-specific behaviour is covered by running the migration against the real database."""

import os
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="ats_test_"))
os.environ["DATABASE_URL"] = f"sqlite:///{(_TMP / 'test.db').as_posix()}"
os.environ["LOG_DIR"] = str(_TMP / "logs")
# Safety switches are pinned for tests: they must never depend on the developer's real .env.
os.environ["TRADING_ENABLED"] = "false"
os.environ["TRADING_MODE"] = "demo"
os.environ["LIVE_TRADING_ALLOWED"] = "false"
os.environ["ALLOW_LIVE_ACCOUNT_CONNECTION"] = "false"
# Most API tests act as a local operator; tests/test_auth.py switches login on explicitly.
os.environ["AUTH_ENABLED"] = "false"
os.environ["SECRET_KEY"] = "test-only-secret-key"
# Most tests want decisions on the first cycle; tests/test_bar_correction.py covers settling.
os.environ["WORKER_SETTLE_S"] = "0"
# Tests must never raise real desktop notifications or call a real webhook.
os.environ["ALERT_DESKTOP"] = "false"
os.environ["ALERT_WEBHOOK_URL"] = ""

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app.models  # noqa: E402,F401
from app.core.config import get_settings  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.seed import seed  # noqa: E402
from app.db.session import SessionLocal, engine  # noqa: E402

TEST_INITIAL_BARS = {"D1": 300, "H4": 400, "H1": 500, "M15": 600, "M5": 800}


@pytest.fixture(autouse=True)
def _small_first_download(monkeypatch):
    """The real first sync fetches ~21k bars per symbol; unit tests only need enough for
    EMA200 and structure. Same code path, ~25x less data."""
    from app.brokers.worker import INITIAL_BARS
    for tf, n in TEST_INITIAL_BARS.items():
        monkeypatch.setitem(INITIAL_BARS, next(k for k in INITIAL_BARS if k.value == tf), n)


@pytest.fixture(autouse=True)
def _fake_terminals_are_running(monkeypatch):
    """Tests use simulated terminals at made-up paths: treat them as open."""
    monkeypatch.setattr("app.brokers.mt5_adapter.terminal_running", lambda path: True)


@pytest.fixture()
def db():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    session = SessionLocal()
    seed(session, get_settings())
    try:
        yield session
    finally:
        session.close()


@pytest.fixture()
def client(db):
    from app.main import app

    with TestClient(app) as c:
        yield c
