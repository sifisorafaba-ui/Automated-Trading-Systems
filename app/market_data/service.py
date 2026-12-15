"""(1) Market Data Service: load completed bars for analysis, validate them, judge freshness.

Collection itself lives in the broker worker (it owns the terminal). This module is what the
rest of the system reads through, and the rules the worker applies before storing a bar.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pandas as pd
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain import Timeframe
from app.market_data.servertime import offset_at, offsets_for, server_to_utc
from app.models import Candle

TF_SECONDS = {Timeframe.D1: 86400, Timeframe.H4: 14400, Timeframe.H1: 3600,
              Timeframe.M15: 900, Timeframe.M5: 300}
COLUMNS = ["open", "high", "low", "close", "tick_volume", "spread_points"]

# Intraday gaps up to this long that are not weekends are normal daily maintenance breaks.
SESSION_BREAK_MAX = timedelta(hours=2, minutes=30)
SPIKE_MULT = 10.0         # bar range vs median range of the previous 50 bars
SPIKE_WINDOW = 50


# ---- single-bar rules (applied before insert) -----------------------------------------
def ohlc_problem(o: float, h: float, low: float, c: float) -> str | None:
    if min(o, h, low, c) <= 0:
        return "non-positive price"
    if h < low:
        return "high below low"
    if not (low <= o <= h and low <= c <= h):
        return "open/close outside high-low range"
    return None


def bar_problem(open_time: datetime, o: float, h: float, low: float, c: float,
                tf: Timeframe, server_offset_min: int, now: datetime) -> str | None:
    """Reason to reject a bar, or None if it is acceptable."""
    if problem := ohlc_problem(o, h, low, c):
        return problem
    if not is_aligned(open_time, tf, server_offset_min):
        return "open time not aligned to timeframe"
    if open_time + timedelta(seconds=TF_SECONDS[tf]) > now + timedelta(seconds=60):
        return "bar not yet complete"
    return None


def is_aligned(open_time: datetime, tf: Timeframe, server_offset_min: int) -> bool:
    """Bars start on timeframe boundaries in broker server time (e.g. D1 at server midnight)."""
    server_epoch = int(open_time.timestamp()) + server_offset_min * 60
    return server_epoch % TF_SECONDS[tf] == 0


# ---- loading ----------------------------------------------------------------------------
def load_frame(db: Session, broker_symbol_id: int, tf: Timeframe, bars: int | None = None,
               until: datetime | None = None) -> pd.DataFrame:
    """Completed bars, oldest first, indexed by UTC open time. `until` is inclusive."""
    q = select(Candle.open_time, Candle.open, Candle.high, Candle.low, Candle.close,
               Candle.tick_volume, Candle.spread_points).where(
        Candle.broker_symbol_id == broker_symbol_id, Candle.timeframe == tf)
    if until is not None:
        q = q.where(Candle.open_time <= until)
    q = q.order_by(Candle.open_time.desc())
    if bars is not None:
        q = q.limit(bars)
    rows = db.execute(q).all()
    return to_frame(rows)


def to_frame(rows) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame(columns=COLUMNS, index=pd.DatetimeIndex([], tz=UTC, name="time"))
    df = pd.DataFrame(rows, columns=["time", *COLUMNS])
    df["time"] = pd.to_datetime(df["time"], utc=True)
    df = df.set_index("time").sort_index()
    for col in COLUMNS:
        df[col] = pd.to_numeric(df[col], errors="coerce").astype(float)
    return df[~df.index.duplicated(keep="last")]


# ---- freshness --------------------------------------------------------------------------
MAX_FRESHNESS_STEPS = 3000


def is_fresh(last_open: datetime | None, tf: Timeframe, now: datetime,
             grace: timedelta = timedelta(minutes=2), server_offset_min: int = 0,
             dst_rule: str = "none") -> bool:
    """True if no bar is missing that should have completed by now.

    A bar that would have opened on a Saturday or Sunday in BROKER SERVER time is not
    expected (markets are shut), so a Monday is not "stale" just because the last daily bar is
    Friday's. Any missing weekday bar - a broken feed, or a market closed mid-week - makes the
    data stale, which is correct: no trading on stale data.
    """
    if last_open is None:
        return False
    if last_open.tzinfo is None:
        last_open = last_open.replace(tzinfo=UTC)
    step = timedelta(seconds=TF_SECONDS[tf])
    if now - (last_open + step) <= step + grace:
        return True
    t = last_open + step                      # first bar that is missing
    for _ in range(MAX_FRESHNESS_STEPS):
        if t + step > now - grace:            # this bar can't have completed yet
            return True
        server = t + timedelta(minutes=offset_at(server_offset_min, dst_rule, t))
        if server.weekday() < 5:              # a weekday bar is missing
            return False
        t += step
    return False


def bar_missing(last_open: datetime | None, tf: Timeframe, now: datetime,
                server_offset_min: int = 0, dst_rule: str = "none") -> bool:
    """True if a weekday bar that has closed by `now` is not stored yet (no grace).

    Bars are counted in broker server time, where they are aligned. Counting in UTC, as
    is_fresh() does, is an hour out for H4/D1 across a DST change and can overlook the first
    bars of that Monday.
    """
    if last_open is None:
        return True
    last_open = last_open if last_open.tzinfo else last_open.replace(tzinfo=UTC)
    step = timedelta(seconds=TF_SECONDS[tf])
    server = last_open + step + timedelta(
        minutes=offset_at(server_offset_min, dst_rule, last_open))
    for _ in range(MAX_FRESHNESS_STEPS):
        if server_to_utc(server + step, server_offset_min, dst_rule) > now:
            return False
        if server.weekday() < 5:
            return True
        server += step
    return True


# ---- quality report ---------------------------------------------------------------------
@dataclass
class Gap:
    start: datetime          # open time of the bar before the gap
    end: datetime            # open time of the bar after the gap
    missing_bars: int
    kind: str                # weekend | session_break | suspicious


@dataclass
class QualityReport:
    timeframe: Timeframe
    bars: int
    first: datetime | None
    last: datetime | None
    gaps: list[Gap] = field(default_factory=list)
    invalid_bars: list[tuple[datetime, str]] = field(default_factory=list)
    misaligned: int = 0
    spikes: list[datetime] = field(default_factory=list)

    @property
    def suspicious_gaps(self) -> list[Gap]:
        return [g for g in self.gaps if g.kind == "suspicious"]

    @property
    def ok(self) -> bool:
        return not (self.suspicious_gaps or self.invalid_bars or self.misaligned)


def _bad_ohlc_mask(df: pd.DataFrame) -> pd.Series:
    o, h, lo, c = df["open"], df["high"], df["low"], df["close"]
    return ((df[["open", "high", "low", "close"]].min(axis=1) <= 0) | (h < lo)
            | (o < lo) | (o > h) | (c < lo) | (c > h))


def _spans_weekend(start: datetime, end: datetime) -> bool:
    """True if the closed period between two bars contains part of a Saturday (UTC)."""
    day = start.date()
    while day <= end.date():
        if day.weekday() == 5:
            return True
        day += timedelta(days=1)
    return False


def quality_report(df: pd.DataFrame, tf: Timeframe, server_offset_min: int,
                   dst_rule: str = "none") -> QualityReport:
    """`server_offset_min` is the broker's standard offset; `dst_rule` per servertime.py."""
    rep = QualityReport(tf, len(df), df.index[0] if len(df) else None,
                        df.index[-1] if len(df) else None)
    if df.empty:
        return rep
    step = TF_SECONDS[tf]
    times = df.index

    for t, row in df[_bad_ohlc_mask(df)].iterrows():
        rep.invalid_bars.append((t.to_pydatetime(),
                                 ohlc_problem(row.open, row.high, row.low, row.close)))
    epoch_s = (times - pd.Timestamp(0, tz=UTC)) // pd.Timedelta(seconds=1)
    offsets = offsets_for(times, server_offset_min, dst_rule).to_numpy()
    server_epoch = epoch_s.to_numpy() + offsets * 60
    rep.misaligned = int((server_epoch % step != 0).sum())

    deltas = (times[1:] - times[:-1]).total_seconds()
    for i, delta in enumerate(deltas):
        missing = int(round(delta / step)) - 1
        if missing <= 0:
            continue
        a, b = times[i].to_pydatetime(), times[i + 1].to_pydatetime()
        if _spans_weekend(a, b):
            kind = "weekend"
        elif tf is not Timeframe.D1 and (b - a) - timedelta(seconds=step) <= SESSION_BREAK_MAX:
            kind = "session_break"
        else:
            kind = "suspicious"   # holiday or a hole in the data; worth a look
        rep.gaps.append(Gap(a, b, missing, kind))

    rng = df["high"] - df["low"]
    baseline = rng.shift(1).rolling(SPIKE_WINDOW, min_periods=SPIKE_WINDOW).median()
    spikes = rng[(baseline > 0) & (rng > SPIKE_MULT * baseline)]
    rep.spikes = [t.to_pydatetime() for t in spikes.index]
    return rep
