"""Versioned risk limits and atomic risk reservations."""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, JSONType, Money, Percent, TimestampMixin, Volume, enum_col
from app.domain import ReservationStatus


class RiskSetting(TimestampMixin, Base):
    """Risk limits. scope='portfolio' (account_id NULL) or scope='account'.

    Rows are versioned: changing a limit inserts a new version and deactivates the old one,
    so every trade can be traced to the limits in force at the time.
    """

    __tablename__ = "risk_settings"
    __table_args__ = (
        UniqueConstraint("scope", "account_id", "version"),
        CheckConstraint(
            "(scope = 'portfolio' AND account_id IS NULL) OR "
            "(scope = 'account' AND account_id IS NOT NULL)",
            name="scope_account",
        ),
        CheckConstraint("risk_per_trade_pct > 0 AND risk_per_trade_pct <= 5", name="risk_bounds"),
        CheckConstraint("min_risk_reward > 0", name="min_rr_positive"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    scope: Mapped[str] = mapped_column(String(10))
    account_id: Mapped[int | None] = mapped_column(ForeignKey("trading_accounts.id"))
    version: Mapped[int] = mapped_column(default=1)
    is_active: Mapped[bool] = mapped_column(default=True)
    approved: Mapped[bool] = mapped_column(default=False)  # provisional until operator approves
    risk_per_trade_pct: Mapped[Decimal] = mapped_column(Percent)
    max_daily_loss_pct: Mapped[Decimal] = mapped_column(Percent)
    max_drawdown_pct: Mapped[Decimal] = mapped_column(Percent)
    max_combined_open_risk_pct: Mapped[Decimal | None] = mapped_column(Percent)  # portfolio
    max_open_trades: Mapped[int]
    max_trades_per_instrument: Mapped[int]
    max_consecutive_losses: Mapped[int]
    min_risk_reward: Mapped[Decimal] = mapped_column(Percent)
    max_spread_points: Mapped[int | None]  # default; broker_symbols can override
    max_slippage_points: Mapped[int | None]
    news_blackout_before_min: Mapped[int] = mapped_column(default=30)
    news_blackout_after_min: Mapped[int] = mapped_column(default=30)
    changed_by: Mapped[str | None] = mapped_column(String(100))


class RiskReservation(TimestampMixin, Base):
    """Risk held against a signal before submission, then against the open position.

    The risk engine sums RESERVED + ACTIVE rows (per account and portfolio-wide) before allowing
    a new trade; reconciliation releases rows whose broker position no longer exists.
    """

    __tablename__ = "risk_reservations"
    __table_args__ = (
        UniqueConstraint("account_id", "signal_id"),
        CheckConstraint("risk_amount > 0", name="positive_risk"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("trading_accounts.id"), index=True)
    signal_id: Mapped[int] = mapped_column(ForeignKey("trading_signals.id"))
    trade_id: Mapped[int | None] = mapped_column(ForeignKey("trades.id"))
    risk_setting_id: Mapped[int] = mapped_column(ForeignKey("risk_settings.id"))
    risk_amount: Mapped[Decimal] = mapped_column(Money)  # account currency
    risk_pct_of_equity: Mapped[Decimal] = mapped_column(Percent)
    equity_at_reservation: Mapped[Decimal] = mapped_column(Money)
    status: Mapped[ReservationStatus] = mapped_column(
        enum_col(ReservationStatus), default=ReservationStatus.RESERVED, index=True
    )
    released_at: Mapped[datetime | None]
    release_reason: Mapped[str | None] = mapped_column(String(100))


class RiskDecision(Base):
    """Outcome of running a signal through every risk gate, with each gate's inputs.

    mode 'shadow' = evaluated for information only (no reservation; used until execution
    exists); 'enforce' = the decision the execution engine acts on.
    """

    __tablename__ = "risk_decisions"
    __table_args__ = (UniqueConstraint("signal_id", "mode"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    signal_id: Mapped[int] = mapped_column(ForeignKey("trading_signals.id"), index=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("trading_accounts.id"), index=True)
    mode: Mapped[str] = mapped_column(String(10))
    approved: Mapped[bool]
    rejected_by: Mapped[str | None] = mapped_column(String(40))
    reason: Mapped[str | None] = mapped_column(String(300))
    volume: Mapped[Decimal | None] = mapped_column(Volume)
    risk_amount: Mapped[Decimal | None] = mapped_column(Money)
    risk_pct_of_equity: Mapped[Decimal | None] = mapped_column(Percent)
    margin_required: Mapped[Decimal | None] = mapped_column(Money)
    equity: Mapped[Decimal | None] = mapped_column(Money)
    reservation_id: Mapped[int | None] = mapped_column(ForeignKey("risk_reservations.id"))
    checks: Mapped[dict] = mapped_column(JSONType, default=dict)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
