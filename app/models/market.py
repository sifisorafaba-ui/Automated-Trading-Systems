"""Candles, per-timeframe analysis snapshots and support/resistance zones."""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, JSONType, enum_col
from app.domain import Bias, Timeframe, ZoneType


class Candle(Base):
    """OHLC bar for one broker symbol. open_time is UTC; only completed bars are stored."""

    __tablename__ = "market_data"
    __table_args__ = (
        UniqueConstraint("broker_symbol_id", "timeframe", "open_time"),
        CheckConstraint("high >= low", name="high_gte_low"),
    )

    # BIGINT on PostgreSQL; SQLite only auto-increments an INTEGER primary key.
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer(), "sqlite"),
                                    primary_key=True)
    broker_symbol_id: Mapped[int] = mapped_column(ForeignKey("broker_symbols.id"))
    timeframe: Mapped[Timeframe] = mapped_column(enum_col(Timeframe))
    open_time: Mapped[datetime]
    open: Mapped[Decimal]
    high: Mapped[Decimal]
    low: Mapped[Decimal]
    close: Mapped[Decimal]
    tick_volume: Mapped[int] = mapped_column(BigInteger, default=0)
    spread_points: Mapped[int | None]
    ingested_at: Mapped[datetime] = mapped_column(server_default=func.now())


class MarketAnalysis(Base):
    """Output of the technical / multi-timeframe engine for one symbol+timeframe at one bar."""

    __tablename__ = "market_analysis"
    __table_args__ = (
        UniqueConstraint("broker_symbol_id", "timeframe", "as_of", "analyzer_version"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    broker_symbol_id: Mapped[int] = mapped_column(ForeignKey("broker_symbols.id"), index=True)
    timeframe: Mapped[Timeframe] = mapped_column(enum_col(Timeframe))
    as_of: Mapped[datetime]  # open_time of the last completed bar used
    analyzer_version: Mapped[str] = mapped_column(String(20))
    bias: Mapped[Bias] = mapped_column(enum_col(Bias))
    structure: Mapped[str | None] = mapped_column(String(20))  # HH_HL | LH_LL | range
    last_bos_price: Mapped[Decimal | None]
    last_choch_price: Mapped[Decimal | None]
    swing_high: Mapped[Decimal | None]
    swing_low: Mapped[Decimal | None]
    ema20: Mapped[Decimal | None]
    ema50: Mapped[Decimal | None]
    ema200: Mapped[Decimal | None]
    rsi14: Mapped[Decimal | None]
    atr14: Mapped[Decimal | None]
    macd: Mapped[Decimal | None]
    macd_signal: Mapped[Decimal | None]
    patterns: Mapped[list] = mapped_column(JSONType, default=list)  # e.g. ["bullish_engulfing"]
    snapshot: Mapped[dict] = mapped_column(JSONType, default=dict)  # full inputs for audit
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class SupportResistanceZone(Base):
    __tablename__ = "support_resistance"
    __table_args__ = (CheckConstraint("price_low <= price_high", name="zone_bounds"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    broker_symbol_id: Mapped[int] = mapped_column(ForeignKey("broker_symbols.id"), index=True)
    timeframe: Mapped[Timeframe] = mapped_column(enum_col(Timeframe))
    zone_type: Mapped[ZoneType] = mapped_column(enum_col(ZoneType))
    # swing | prev_day_high | prev_day_low | prev_week_high | session_high | supply | demand ...
    source: Mapped[str] = mapped_column(String(30))
    price_low: Mapped[Decimal]
    price_high: Mapped[Decimal]
    strength: Mapped[int] = mapped_column(default=1)  # e.g. touch count / scoring
    first_seen_at: Mapped[datetime]
    last_tested_at: Mapped[datetime | None]
    broken_at: Mapped[datetime | None]
    retested_at: Mapped[datetime | None]
    is_active: Mapped[bool] = mapped_column(default=True)
    meta: Mapped[dict] = mapped_column(JSONType, default=dict)
