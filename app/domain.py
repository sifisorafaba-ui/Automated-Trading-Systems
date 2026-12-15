"""Shared enums used by models, services and the API."""

from enum import StrEnum


class Timeframe(StrEnum):
    D1 = "D1"
    H4 = "H4"
    H1 = "H1"
    M15 = "M15"
    M5 = "M5"


HIGHER_TIMEFRAMES = (Timeframe.D1, Timeframe.H4, Timeframe.H1)
ENTRY_TIMEFRAMES = (Timeframe.M15, Timeframe.M5)


class CanonicalInstrument(StrEnum):
    XAUUSD = "XAUUSD"
    US30 = "US30"
    NAS100 = "NAS100"


class BrokerCode(StrEnum):
    RCG = "RCG"
    EXNESS = "EXNESS"


class AccountMode(StrEnum):
    DEMO = "demo"
    LIVE = "live"


class ConnectionStatus(StrEnum):
    UNKNOWN = "unknown"
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"  # terminal unreachable or not logged in; worker is retrying
    BLOCKED = "blocked"            # refused by a safety rule (e.g. live account in demo phase)


class MappingSource(StrEnum):
    DISCOVERED = "discovered"      # found automatically from the terminal's symbol list
    MANUAL = "manual"              # set by the operator; discovery never overwrites it


class Direction(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class Bias(StrEnum):
    BULLISH = "bullish"
    BEARISH = "bearish"
    RANGING = "ranging"
    NEUTRAL = "neutral"


class ZoneType(StrEnum):
    SUPPORT = "support"
    RESISTANCE = "resistance"


class SignalStatus(StrEnum):
    DETECTED = "detected"          # setup found, awaiting confirmation
    CONFIRMED = "confirmed"        # all strategy rules passed
    REJECTED = "rejected"          # blocked by strategy, risk or news rule
    EXPIRED = "expired"
    EXECUTED = "executed"
    SUPERSEDED = "superseded"      # another signal already used the same setup


class TradeStatus(StrEnum):
    PENDING = "pending"            # request built, not yet sent
    SUBMITTED = "submitted"
    OPEN = "open"                  # broker confirmed position + stop
    UNPROTECTED = "unprotected"    # stop not verified; emergency procedure must run
    CLOSED = "closed"
    REJECTED = "rejected"
    FAILED = "failed"


class TradeEventType(StrEnum):
    ORDER_SENDING = "order_sending"      # saved before the broker is contacted
    ORDER_SUBMITTED = "order_submitted"
    ORDER_REJECTED = "order_rejected"
    FILLED = "filled"
    PARTIAL_FILL = "partial_fill"
    STOP_VERIFIED = "stop_verified"
    STOP_VERIFICATION_FAILED = "stop_verification_failed"
    SL_MODIFIED = "sl_modified"
    TP_MODIFIED = "tp_modified"
    BREAK_EVEN = "break_even"
    TRAILING_UPDATE = "trailing_update"
    PARTIAL_CLOSE = "partial_close"
    CLOSED = "closed"
    EMERGENCY_CLOSE = "emergency_close"
    RECONCILED = "reconciled"


class ReservationStatus(StrEnum):
    RESERVED = "reserved"
    ACTIVE = "active"              # backing an open position
    RELEASED = "released"


class NewsImpact(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class AuditCategory(StrEnum):
    ANALYSIS = "analysis"
    SIGNAL = "signal"
    RISK = "risk"
    EXECUTION = "execution"
    BROKER = "broker"
    NEWS = "news"
    CONTROL = "control"            # operator actions: enable/disable/emergency stop
    SYSTEM = "system"


class Severity(StrEnum):
    DEBUG = "debug"
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"
