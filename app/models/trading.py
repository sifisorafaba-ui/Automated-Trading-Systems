"""Strategy versions, signals, trades and the trade event log.

Protection rules are enforced in the schema as well as in code:
* every signal and every trade has a stop-loss on the correct side of the entry;
* a signal can back at most one trade per account (duplicate-order guard);
* a broker position ticket maps to exactly one trade per account.
"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, JSONType, Money, TimestampMixin, Volume, enum_col
from app.domain import Bias, Direction, SignalStatus, Timeframe, TradeEventType, TradeStatus

_SL_SIDE = (
    "(direction = 'BUY' AND {sl} < {entry}) OR (direction = 'SELL' AND {sl} > {entry})"
)
_TP_SIDE = (
    "take_profit IS NULL OR (direction = 'BUY' AND take_profit > {entry}) "
    "OR (direction = 'SELL' AND take_profit < {entry})"
)


_USES_SETUP = "opportunity_key IS NOT NULL AND status <> 'rejected'"


class StrategySetting(TimestampMixin, Base):
    """Versioned, immutable-once-used strategy parameters. Change = new version row."""

    __tablename__ = "strategy_settings"
    __table_args__ = (UniqueConstraint("name", "version"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(50))
    version: Mapped[int]
    description: Mapped[str | None] = mapped_column(Text)
    # Entry rules: timeframe alignment, required confirmations, indicator filters, R:R targets.
    parameters: Mapped[dict] = mapped_column(JSONType, default=dict)
    # Break-even, trailing, partial close, time exit.
    trade_management: Mapped[dict] = mapped_column(JSONType, default=dict)
    is_active: Mapped[bool] = mapped_column(default=False)


signal_analysis_links = Table(
    "signal_analysis_links",
    Base.metadata,
    Column("signal_id", ForeignKey("trading_signals.id", ondelete="CASCADE"), primary_key=True),
    Column("analysis_id", ForeignKey("market_analysis.id"), primary_key=True),
)


class TradingSignal(TimestampMixin, Base):
    __tablename__ = "trading_signals"
    __table_args__ = (
        CheckConstraint("stop_loss > 0 AND entry_price > 0", name="positive_prices"),
        CheckConstraint(_SL_SIDE.format(sl="stop_loss", entry="entry_price"), name="sl_side"),
        CheckConstraint(_TP_SIDE.format(entry="entry_price"), name="tp_side"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    # Deterministic id (strategy+version+symbol+direction+trigger bar): processed only once.
    signal_uid: Mapped[str] = mapped_column(String(100), unique=True)
    # symbol:direction:setup type:setup bar. The same for every strategy that sees this setup.
    opportunity_key: Mapped[str | None] = mapped_column(String(120), index=True)
    strategy_setting_id: Mapped[int] = mapped_column(ForeignKey("strategy_settings.id"))
    account_id: Mapped[int] = mapped_column(ForeignKey("trading_accounts.id"), index=True)
    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"), index=True)
    broker_symbol_id: Mapped[int] = mapped_column(ForeignKey("broker_symbols.id"))
    direction: Mapped[Direction] = mapped_column(enum_col(Direction))
    setup_type: Mapped[str] = mapped_column(String(50))  # e.g. bos_retest, sr_rejection
    trigger_timeframe: Mapped[Timeframe] = mapped_column(enum_col(Timeframe))
    trigger_bar_time: Mapped[datetime]
    d1_bias: Mapped[Bias] = mapped_column(enum_col(Bias))
    h4_bias: Mapped[Bias] = mapped_column(enum_col(Bias))
    h1_bias: Mapped[Bias] = mapped_column(enum_col(Bias))
    m15_setup_confirmed: Mapped[bool] = mapped_column(default=False)
    m5_entry_confirmed: Mapped[bool] = mapped_column(default=False)
    entry_price: Mapped[Decimal]
    stop_loss: Mapped[Decimal]
    take_profit: Mapped[Decimal | None]
    risk_reward: Mapped[Decimal | None]
    score: Mapped[Decimal | None]  # ranking only; never overrides mandatory checks
    status: Mapped[SignalStatus] = mapped_column(
        enum_col(SignalStatus), default=SignalStatus.DETECTED, index=True
    )
    rejection_reason: Mapped[str | None] = mapped_column(String(200))
    decision_inputs: Mapped[dict] = mapped_column(JSONType, default=dict)  # immutable snapshot

    analyses = relationship("MarketAnalysis", secondary=signal_analysis_links)
    strategy: Mapped[StrategySetting] = relationship()


class Trade(TimestampMixin, Base):
    __tablename__ = "trades"
    __table_args__ = (
        UniqueConstraint("account_id", "broker_position_ticket"),
        UniqueConstraint("account_id", "signal_id"),
        CheckConstraint("volume > 0", name="positive_volume"),
        CheckConstraint("stop_loss > 0", name="stop_loss_required"),
        # The stop at entry must protect. The *current* stop may later move to break-even or
        # beyond (trailing), so the side rule applies to initial_stop_loss.
        CheckConstraint(_SL_SIDE.format(sl="initial_stop_loss", entry="requested_price"),
                        name="initial_sl_side"),
        CheckConstraint(_TP_SIDE.format(entry="requested_price"), name="tp_side"),
        # One trade per setup and account, whichever strategy found it. A trade the broker
        # refused does not use the setup up; one whose outcome was unclear does.
        Index("uq_trades_account_opportunity", "account_id", "opportunity_key", unique=True,
              postgresql_where=text(_USES_SETUP), sqlite_where=text(_USES_SETUP)),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("trading_accounts.id"), index=True)
    broker_id: Mapped[int] = mapped_column(ForeignKey("brokers.id"), index=True)
    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"), index=True)
    broker_symbol_id: Mapped[int] = mapped_column(ForeignKey("broker_symbols.id"))
    signal_id: Mapped[int | None] = mapped_column(ForeignKey("trading_signals.id"))
    opportunity_key: Mapped[str | None] = mapped_column(String(120))
    strategy_setting_id: Mapped[int | None] = mapped_column(ForeignKey("strategy_settings.id"))
    direction: Mapped[Direction] = mapped_column(enum_col(Direction))
    volume: Mapped[Decimal] = mapped_column(Volume)
    requested_price: Mapped[Decimal]
    fill_price: Mapped[Decimal | None]
    stop_loss: Mapped[Decimal]  # mandatory; current broker-side value after verification
    initial_stop_loss: Mapped[Decimal]
    take_profit: Mapped[Decimal | None]
    stop_verified_at: Mapped[datetime | None]
    status: Mapped[TradeStatus] = mapped_column(
        enum_col(TradeStatus), default=TradeStatus.PENDING, index=True
    )
    broker_order_ticket: Mapped[int | None] = mapped_column(BigInteger)
    broker_position_ticket: Mapped[int | None] = mapped_column(BigInteger)
    magic_number: Mapped[int | None] = mapped_column(Integer)
    planned_risk_amount: Mapped[Decimal] = mapped_column(Money)  # account currency
    planned_risk_pct: Mapped[Decimal]
    opened_at: Mapped[datetime | None]
    closed_at: Mapped[datetime | None]
    close_price: Mapped[Decimal | None]
    close_reason: Mapped[str | None] = mapped_column(String(50))  # sl | tp | manual | emergency
    realized_pnl: Mapped[Decimal | None] = mapped_column(Money)
    commission: Mapped[Decimal | None] = mapped_column(Money)
    swap: Mapped[Decimal | None] = mapped_column(Money)
    r_multiple: Mapped[Decimal | None]
    management_state: Mapped[dict] = mapped_column(JSONType, default=dict)  # BE moved, trailing...

    events: Mapped[list["TradeEvent"]] = relationship(
        back_populates="trade", order_by="TradeEvent.occurred_at"
    )


class TradeEvent(Base):
    """Append-only log of everything that happened to a trade, including raw broker responses."""

    __tablename__ = "trade_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    trade_id: Mapped[int] = mapped_column(ForeignKey("trades.id"), index=True)
    event_type: Mapped[TradeEventType] = mapped_column(enum_col(TradeEventType))
    occurred_at: Mapped[datetime] = mapped_column(server_default=func.now())
    broker_retcode: Mapped[int | None]
    broker_comment: Mapped[str | None] = mapped_column(String(200))
    old_stop_loss: Mapped[Decimal | None]
    new_stop_loss: Mapped[Decimal | None]
    old_take_profit: Mapped[Decimal | None]
    new_take_profit: Mapped[Decimal | None]
    price: Mapped[Decimal | None]
    volume: Mapped[Decimal | None] = mapped_column(Volume)
    payload: Mapped[dict] = mapped_column(JSONType, default=dict)  # request + raw response

    trade: Mapped[Trade] = relationship(back_populates="events")
