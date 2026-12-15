"""Import every model so Base.metadata is complete (Alembic and tests rely on this)."""

from app.models.broker import (
    AccountSnapshot,
    Broker,
    BrokerSymbol,
    Instrument,
    TradingAccount,
)
from app.models.market import Candle, MarketAnalysis, SupportResistanceZone
from app.models.risk import RiskDecision, RiskReservation, RiskSetting
from app.models.system import (
    AuditEvent,
    LiveStatus,
    NewsEvent,
    StrategyControl,
    TradingControl,
    User,
)
from app.models.trading import (
    StrategySetting,
    Trade,
    TradeEvent,
    TradingSignal,
    signal_analysis_links,
)

__all__ = [
    "AccountSnapshot",
    "AuditEvent",
    "Broker",
    "BrokerSymbol",
    "Candle",
    "Instrument",
    "LiveStatus",
    "MarketAnalysis",
    "NewsEvent",
    "RiskDecision",
    "RiskReservation",
    "RiskSetting",
    "StrategyControl",
    "StrategySetting",
    "SupportResistanceZone",
    "Trade",
    "TradeEvent",
    "TradingAccount",
    "TradingControl",
    "TradingSignal",
    "User",
    "signal_analysis_links",
]
