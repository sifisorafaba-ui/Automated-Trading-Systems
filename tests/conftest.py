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

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app.models  # noqa: E402,F401
from app.core.config import get_settings  # noqa: E402
from app.db.base import Base  # noqa: E402
from app.db.seed import seed  # noqa: E402
from app.db.session import SessionLocal, engine  # noqa: E402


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
