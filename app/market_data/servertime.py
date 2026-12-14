"""Broker server time -> UTC, including daylight saving.

MT5 timestamps are in the broker's server time. Many brokers run "New York close" servers:
UTC+2 in winter and UTC+3 while the US is on daylight saving time (rule "us"). Others are fixed
(rule "none", e.g. Exness at UTC+0) or follow European DST (rule "eu").

The worker measures the *current* offset from a live tick; the rule then gives the offset for
any historical bar, so bars from the other half of the year are converted correctly.

Verified 2026-12-11 from stored data: RCG Markets follows "us" (US-open volume spike sits at the
same stored hour in summer and winter); Exness is "none".
"""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

RULE_ZONES = {"us": "America/New_York", "eu": "Europe/London"}
DST_SHIFT_MIN = 60
# Per-broker default; override with brokers.adapter_config["server_dst"].
DEFAULT_RULES = {"RCG": "us", "EXNESS": "none"}


def rule_for(broker) -> str:
    """DST rule for a Broker row."""
    code = broker.code.value if hasattr(broker.code, "value") else str(broker.code)
    return (broker.adapter_config or {}).get("server_dst", DEFAULT_RULES.get(code, "none"))


def dst_active(rule: str, at_utc: datetime) -> bool:
    zone = RULE_ZONES.get(rule)
    if zone is None:
        return False
    local = at_utc.astimezone(ZoneInfo(zone))
    return bool(local.dst())


def standard_offset(measured_offset_min: int, rule: str, now_utc: datetime) -> int:
    """Strip the DST hour from an offset measured now."""
    return measured_offset_min - (DST_SHIFT_MIN if dst_active(rule, now_utc) else 0)


def offset_at(standard_offset_min: int, rule: str, at_utc: datetime) -> int:
    return standard_offset_min + (DST_SHIFT_MIN if dst_active(rule, at_utc) else 0)


def server_to_utc(server_time: datetime, standard_offset_min: int, rule: str) -> datetime:
    """`server_time` is the MT5 timestamp read as if it were UTC."""
    if rule in RULE_ZONES:
        candidate = server_time - timedelta(minutes=standard_offset_min + DST_SHIFT_MIN)
        if dst_active(rule, candidate):
            return candidate
    return server_time - timedelta(minutes=standard_offset_min)


def offsets_for(index: pd.DatetimeIndex, standard_offset_min: int, rule: str) -> pd.Series:
    """Server offset (minutes) in force at each UTC timestamp of `index`."""
    zone = RULE_ZONES.get(rule)
    if zone is None or len(index) == 0:
        return pd.Series(standard_offset_min, index=index, dtype="int64")
    local = index.tz_convert(zone)
    utc_naive = index.tz_convert(UTC).tz_localize(None)
    local_offset = (local.tz_localize(None) - utc_naive) // pd.Timedelta(minutes=1)
    january = datetime(index[0].year, 1, 15, tzinfo=UTC).astimezone(ZoneInfo(zone))
    standard_local = int(january.utcoffset().total_seconds() // 60)
    dst = (pd.Series(local_offset, index=index) != standard_local).astype("int64")
    return standard_offset_min + dst * DST_SHIFT_MIN


def server_days(index: pd.DatetimeIndex, standard_offset_min: int, rule: str) -> pd.DatetimeIndex:
    """Broker trading day of each bar (server-time date), as a UTC-naive-midnight index."""
    shift = pd.to_timedelta(offsets_for(index, standard_offset_min, rule).to_numpy(), unit="m")
    return (index + shift).floor("D")
