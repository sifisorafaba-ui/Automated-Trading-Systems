"""News events, audit log and global trading controls."""

from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, JSONType, TimestampMixin, enum_col
from app.domain import AccountMode, AuditCategory, NewsImpact, Severity


class NewsEvent(TimestampMixin, Base):
    """Economic-calendar event from an authorised provider. scheduled_at is UTC."""

    __tablename__ = "news_events"
    __table_args__ = (UniqueConstraint("provider", "provider_event_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(50))
    provider_event_id: Mapped[str] = mapped_column(String(100))
    title: Mapped[str] = mapped_column(String(200))
    category: Mapped[str | None] = mapped_column(String(50))  # rates | inflation | employment ...
    country: Mapped[str | None] = mapped_column(String(50))
    currency: Mapped[str | None] = mapped_column(String(3), index=True)
    impact: Mapped[NewsImpact] = mapped_column(enum_col(NewsImpact), index=True)
    scheduled_at: Mapped[datetime] = mapped_column(index=True)
    actual: Mapped[str | None] = mapped_column(String(50))
    forecast: Mapped[str | None] = mapped_column(String(50))
    previous: Mapped[str | None] = mapped_column(String(50))
    affected_instruments: Mapped[list] = mapped_column(JSONType, default=list)  # ["XAUUSD", ...]
    raw: Mapped[dict] = mapped_column(JSONType, default=dict)


class AuditEvent(Base):
    """Append-only record of analysis, signals, risk decisions, broker responses and operator
    actions. Serves as both system_logs and audit_events from the spec."""

    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    occurred_at: Mapped[datetime] = mapped_column(server_default=func.now(), index=True)
    category: Mapped[AuditCategory] = mapped_column(enum_col(AuditCategory), index=True)
    severity: Mapped[Severity] = mapped_column(enum_col(Severity), default=Severity.INFO)
    source: Mapped[str] = mapped_column(String(50))  # component name
    action: Mapped[str] = mapped_column(String(50))  # e.g. signal_rejected, emergency_stop
    message: Mapped[str] = mapped_column(Text)
    actor: Mapped[str | None] = mapped_column(String(100))  # operator for control actions
    account_id: Mapped[int | None] = mapped_column(ForeignKey("trading_accounts.id"))
    signal_id: Mapped[int | None] = mapped_column(ForeignKey("trading_signals.id"))
    trade_id: Mapped[int | None] = mapped_column(ForeignKey("trades.id"))
    details: Mapped[dict] = mapped_column(JSONType, default=dict)


class TradingControl(Base):
    """Single-row table holding global switches. Per-broker and per-instrument switches live on
    trading_accounts.trading_enabled and broker_symbols.trading_enabled."""

    __tablename__ = "trading_controls"
    __table_args__ = (CheckConstraint("id = 1", name="singleton"),)

    id: Mapped[int] = mapped_column(primary_key=True, default=1)
    auto_trading_enabled: Mapped[bool] = mapped_column(default=False)
    emergency_stop_active: Mapped[bool] = mapped_column(default=False)
    mode: Mapped[AccountMode] = mapped_column(enum_col(AccountMode), default=AccountMode.DEMO)
    reason: Mapped[str | None] = mapped_column(String(200))
    # Operator asked to close every position of this system; workers act on it each cycle
    # until the emergency stop is reset.
    close_all_requested_at: Mapped[datetime | None]
    close_all_requested_by: Mapped[str | None] = mapped_column(String(100))
    updated_by: Mapped[str | None] = mapped_column(String(100))
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class User(Base):
    """Dashboard/API user. role: 'viewer' (read only) or 'operator' (may change controls,
    limits and mappings). Passwords are stored as scrypt hashes only."""

    __tablename__ = "users"
    __table_args__ = (CheckConstraint("role IN ('viewer', 'operator')", name="role"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    username: Mapped[str] = mapped_column(String(50), unique=True)
    password_hash: Mapped[str] = mapped_column(String(300))
    role: Mapped[str] = mapped_column(String(10))
    is_active: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    last_login_at: Mapped[datetime | None]
