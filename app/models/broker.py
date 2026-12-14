"""Brokers, MT5 accounts, canonical instruments and broker-specific symbol mappings."""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import BigInteger, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, JSONType, Money, TimestampMixin, Volume, enum_col
from app.domain import (
    AccountMode,
    BrokerCode,
    CanonicalInstrument,
    ConnectionStatus,
    MappingSource,
)


class Broker(TimestampMixin, Base):
    __tablename__ = "brokers"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[BrokerCode] = mapped_column(enum_col(BrokerCode), unique=True)
    name: Mapped[str] = mapped_column(String(100))
    # Adapter options (e.g. symbol suffix hints, filling-mode preference). No secrets.
    adapter_config: Mapped[dict] = mapped_column(JSONType, default=dict)
    is_active: Mapped[bool] = mapped_column(default=True)

    accounts: Mapped[list["TradingAccount"]] = relationship(back_populates="broker")


class TradingAccount(TimestampMixin, Base):
    """An MT5 account. Passwords are never stored: the MT5 terminal holds the login session."""

    __tablename__ = "trading_accounts"
    __table_args__ = (UniqueConstraint("broker_id", "login", "server"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    broker_id: Mapped[int] = mapped_column(ForeignKey("brokers.id"), index=True)
    label: Mapped[str] = mapped_column(String(100))
    login: Mapped[int]
    server: Mapped[str] = mapped_column(String(100))
    currency: Mapped[str] = mapped_column(String(3))
    mode: Mapped[AccountMode] = mapped_column(enum_col(AccountMode), default=AccountMode.DEMO)
    terminal_path: Mapped[str | None] = mapped_column(String(260))
    # Per-broker activation from the dashboard. Off until the operator turns it on.
    trading_enabled: Mapped[bool] = mapped_column(default=False)
    is_active: Mapped[bool] = mapped_column(default=True)
    last_connected_at: Mapped[datetime | None]
    last_balance: Mapped[Decimal | None]
    last_equity: Mapped[Decimal | None]
    # Connection health, written by this account's worker on every heartbeat.
    connection_status: Mapped[ConnectionStatus] = mapped_column(
        enum_col(ConnectionStatus), default=ConnectionStatus.UNKNOWN
    )
    last_heartbeat_at: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(String(500))
    company: Mapped[str | None] = mapped_column(String(100))  # as reported by the terminal
    leverage: Mapped[int | None]
    terminal_build: Mapped[int | None]
    # STANDARD (non-daylight-saving) broker server time minus UTC, in minutes. The DST rule
    # (brokers.adapter_config.server_dst, see app/market_data/servertime.py) adds the summer
    # hour where applicable. MT5 bar times are in server time.
    server_utc_offset_min: Mapped[int | None]

    broker: Mapped[Broker] = relationship(back_populates="accounts")
    symbols: Mapped[list["BrokerSymbol"]] = relationship(back_populates="account")


class Instrument(TimestampMixin, Base):
    """Canonical instrument (XAUUSD, US30, NAS100), independent of broker naming."""

    __tablename__ = "instruments"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[CanonicalInstrument] = mapped_column(enum_col(CanonicalInstrument), unique=True)
    description: Mapped[str] = mapped_column(String(100))
    asset_class: Mapped[str] = mapped_column(String(20))  # metal | index
    is_active: Mapped[bool] = mapped_column(default=True)


class BrokerSymbol(TimestampMixin, Base):
    """Broker/account-specific symbol and its contract specification (discovered from MT5).

    Spec fields stay NULL until Phase 2 discovery fills them; the risk engine must refuse to
    size a trade while any of them is missing.
    """

    __tablename__ = "broker_symbols"
    __table_args__ = (
        UniqueConstraint("account_id", "instrument_id"),
        UniqueConstraint("account_id", "symbol"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("trading_accounts.id"), index=True)
    instrument_id: Mapped[int] = mapped_column(ForeignKey("instruments.id"), index=True)
    symbol: Mapped[str] = mapped_column(String(50))  # e.g. XAUUSD, XAUUSDm, US30.cash
    mapping_source: Mapped[MappingSource] = mapped_column(
        enum_col(MappingSource), default=MappingSource.DISCOVERED
    )
    trade_mode: Mapped[int | None]  # MT5 SYMBOL_TRADE_MODE_*; 4 = full trading
    description: Mapped[str | None] = mapped_column(String(100))
    digits: Mapped[int | None]
    contract_size: Mapped[Decimal | None]
    tick_size: Mapped[Decimal | None]
    tick_value: Mapped[Decimal | None]
    volume_min: Mapped[Decimal | None] = mapped_column(Volume)
    volume_max: Mapped[Decimal | None] = mapped_column(Volume)
    volume_step: Mapped[Decimal | None] = mapped_column(Volume)
    stops_level_points: Mapped[int | None]
    freeze_level_points: Mapped[int | None]
    profit_currency: Mapped[str | None] = mapped_column(String(3))
    margin_currency: Mapped[str | None] = mapped_column(String(3))
    max_spread_points: Mapped[int | None]  # operator limit; trades blocked above this
    max_slippage_points: Mapped[int | None]
    raw_spec: Mapped[dict] = mapped_column(JSONType, default=dict)  # full symbol_info snapshot
    spec_updated_at: Mapped[datetime | None]
    # Per-instrument activation on this account. Off by default.
    trading_enabled: Mapped[bool] = mapped_column(default=False)

    account: Mapped[TradingAccount] = relationship(back_populates="symbols")
    instrument: Mapped[Instrument] = relationship()


class AccountSnapshot(Base):
    """Balance/equity history, one row per heartbeat. Basis for daily loss and drawdown."""

    __tablename__ = "account_snapshots"

    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer(), "sqlite"),
                                    primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("trading_accounts.id"), index=True)
    taken_at: Mapped[datetime] = mapped_column(server_default=func.now(), index=True)
    balance: Mapped[Decimal] = mapped_column(Money)
    equity: Mapped[Decimal] = mapped_column(Money)
    margin: Mapped[Decimal] = mapped_column(Money)
    margin_free: Mapped[Decimal] = mapped_column(Money)
    margin_level: Mapped[Decimal | None]
    profit: Mapped[Decimal] = mapped_column(Money)
    # Net deposits/withdrawals/credits since UTC midnight (not trading P/L). Daily loss is
    # measured against start-of-day equity plus this, so a top-up can't hide a loss and a
    # withdrawal can't look like one.
    cash_flow_today: Mapped[Decimal | None] = mapped_column(Money)
