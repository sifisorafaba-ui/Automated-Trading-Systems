"""Fast market monitoring for one broker worker (redesign Phase 1).

Every MARKET_POLL_S the worker calls `poll()`:

1. Read the latest tick of each tradable symbol (`adapter.latest_tick`): bid/ask, broker tick
   time in UTC, age and terminal call duration.
2. For each timeframe, the next completed bar is due when a tick arrives at or after the close
   of the bar that follows the last stored one. MT5 only starts a new bar on the first tick
   after the boundary, so a tick past the close means that bar is complete. Ticks drive it,
   so weekends, holidays and illiquid gaps need no calendar: no ticks, nothing due.
3. When a bar is due, fetch only the few newest completed bars and store them through the
   worker's own `_insert_bars` (same validation, same unique key, duplicates ignored). If the
   terminal hasn't built the bar yet, retry with a short back-off. If the broker skipped a
   bar, ask for the forming bar to learn when the next one is really due.

Not done here (later phases): analysis and strategy timing (Phases 2-3), entry gating on tick
age (staleness is measured and logged only). Trade protection is not run here: it keeps its
own slow-cycle cadence in the worker and runs first in that cycle.
"""

import logging
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.brokers.interfaces import BrokerAdapter, BrokerError, MarketTick
from app.domain import Timeframe
from app.market_data.service import TF_SECONDS
from app.models import Candle

log = logging.getLogger(__name__)

RETRY_S = (1, 2, 5, 10, 30)          # bar due but not built yet: back-off between attempts
WINDOW = 600                          # samples kept for the rolling metrics


@dataclass
class _SymbolState:
    broker_symbol_id: int
    symbol: str
    last_open: dict[Timeframe, datetime | None] = field(default_factory=dict)
    due: dict[Timeframe, datetime] = field(default_factory=dict)
    retry_at: dict[Timeframe, datetime] = field(default_factory=dict)
    misses: dict[Timeframe, int] = field(default_factory=dict)
    tick: MarketTick | None = None
    stale: bool = False


@dataclass
class MarketMetrics:
    poll_ms: deque = field(default_factory=lambda: deque(maxlen=WINDOW))
    tick_call_ms: deque = field(default_factory=lambda: deque(maxlen=WINDOW))
    sync_ms: deque = field(default_factory=lambda: deque(maxlen=WINDOW))
    # seconds from a bar's close to it being stored, per timeframe
    detect_s: dict[str, deque] = field(default_factory=dict)
    # seconds from an M5 bar's close to the strategy's decision on it
    decide_s: deque = field(default_factory=lambda: deque(maxlen=WINDOW))
    bars_stored: int = 0
    fetches: int = 0
    misses: int = 0
    tick_errors: int = 0

    def detected(self, tf: Timeframe, seconds: float) -> None:
        self.detect_s.setdefault(tf.value, deque(maxlen=WINDOW)).append(seconds)

    @staticmethod
    def _pct(values, q: float) -> float | None:
        v = sorted(values)
        if not v:
            return None
        return round(v[min(len(v) - 1, math.ceil(q * len(v)) - 1)], 3)

    def summary(self) -> dict:
        p = self._pct
        return {
            "poll_ms_p50": p(self.poll_ms, .5), "poll_ms_p95": p(self.poll_ms, .95),
            "tick_call_ms_p50": p(self.tick_call_ms, .5),
            "tick_call_ms_p95": p(self.tick_call_ms, .95),
            "sync_ms_p50": p(self.sync_ms, .5), "sync_ms_p95": p(self.sync_ms, .95),
            "detect_s": {tf: {"n": len(v), "p50": p(v, .5), "p95": p(v, .95),
                              "p99": p(v, .99), "max": round(max(v), 3)}
                         for tf, v in self.detect_s.items() if v},
            "decide_s": {"n": len(self.decide_s), "p50": p(self.decide_s, .5),
                         "p95": p(self.decide_s, .95), "p99": p(self.decide_s, .99)},
            "bars_stored": self.bars_stored, "fetches": self.fetches, "misses": self.misses,
            "tick_errors": self.tick_errors,
        }


InsertFn = Callable[..., tuple[int, list[str]]]


class MarketMonitor:
    def __init__(self, adapter: BrokerAdapter, insert: InsertFn, max_bars: dict,
                 max_tick_age_s: float, on_rejected: Callable[[Session, str, Timeframe,
                                                               list[str]], None] | None = None):
        self.adapter = adapter
        self.insert = insert
        self.max_bars = max_bars
        self.max_tick_age_s = max_tick_age_s
        self.on_rejected = on_rejected
        self.symbols: dict[int, _SymbolState] = {}
        self.metrics = MarketMetrics()

    # ---- lifecycle ----------------------------------------------------------------------
    def configure(self, mappings: list[tuple[int, str]]) -> None:
        """Set the symbols to watch (broker_symbol_id, symbol). Called on each slow cycle;
        cached bar times are dropped so the slow catch-up's inserts are picked up."""
        keep = {}
        for bs_id, symbol in mappings:
            old = self.symbols.get(bs_id)
            st = _SymbolState(bs_id, symbol)
            if old is not None and old.symbol == symbol:
                st.tick, st.stale, st.misses = old.tick, old.stale, old.misses
            keep[bs_id] = st
        self.symbols = keep

    def last_m5(self) -> dict[int, datetime]:
        """Open time of the newest stored M5 bar per broker symbol, as last seen by poll()."""
        return {i: t for i, st in self.symbols.items()
                if (t := st.last_open.get(Timeframe.M5)) is not None}

    def latest_ticks(self) -> dict[str, MarketTick]:
        return {s.symbol: s.tick for s in self.symbols.values() if s.tick is not None}

    # ---- one poll -----------------------------------------------------------------------
    def poll(self, db: Session, offset_min: int, rule: str, now: datetime) -> int:
        """Read ticks and store newly completed bars. Returns the number of bars stored.
        A tick error on one symbol is counted and skipped; it never stops the others."""
        t0 = time.perf_counter()
        stored = 0
        for st in self.symbols.values():
            try:
                tick = self.adapter.latest_tick(st.symbol, offset_min, rule)
            except BrokerError as exc:
                self.metrics.tick_errors += 1
                log.debug("%s: no tick (%s)", st.symbol, exc)
                if not self.adapter.is_connected():
                    raise
                continue
            st.tick = tick
            self.metrics.tick_call_ms.append(tick.call_ms)
            stale = tick.age_s > self.max_tick_age_s
            if stale != st.stale:
                st.stale = stale
                log.log(logging.WARNING if stale else logging.INFO, "%s quote %s (tick age %.1fs)",
                        st.symbol, "STALE" if stale else "fresh again", tick.age_s)
            for tf in Timeframe:
                stored += self._maybe_sync(db, st, tf, tick, offset_min, rule, now)
        self.metrics.poll_ms.append(round((time.perf_counter() - t0) * 1000, 3))
        return stored

    def _last_open(self, db: Session, st: _SymbolState, tf: Timeframe) -> datetime | None:
        if tf not in st.last_open:
            last = db.scalar(select(func.max(Candle.open_time)).where(
                Candle.broker_symbol_id == st.broker_symbol_id, Candle.timeframe == tf))
            st.last_open[tf] = _utc(last) if last is not None else None
        return st.last_open[tf]

    def _maybe_sync(self, db: Session, st: _SymbolState, tf: Timeframe, tick: MarketTick,
                    offset_min: int, rule: str, now: datetime) -> int:
        last = self._last_open(db, st, tf)
        if last is None:
            return 0                     # first download is the slow catch-up's job
        step = timedelta(seconds=TF_SECONDS[tf])
        due = st.due.get(tf) or last + 2 * step
        if tick.time_utc < due or now < st.retry_at.get(tf, now):
            return 0
        t0 = time.perf_counter()
        behind = (tick.time_utc - last) / step
        count = min(self.max_bars[tf], max(3, math.ceil(behind) + 2))
        bars = self.adapter.bars(st.symbol, tf, count, offset_min, rule)
        inserted, rejected = self.insert(db, st.broker_symbol_id, tf, bars, last, offset_min,
                                         rule, now)
        self.metrics.fetches += 1
        self.metrics.sync_ms.append(round((time.perf_counter() - t0) * 1000, 3))
        if rejected and self.on_rejected:
            self.on_rejected(db, st.symbol, tf, rejected)
        newest = max((b.open_time for b in bars if b.open_time > last), default=None)
        if inserted and newest is not None:
            self.metrics.bars_stored += inserted
            self.metrics.detected(tf, (now - (newest + step)).total_seconds())
            st.last_open[tf] = newest
            st.due.pop(tf, None)
            st.retry_at.pop(tf, None)
            st.misses[tf] = 0
            return inserted
        # Nothing new. Either the terminal hasn't built the bar yet (retry soon) or the broker
        # skipped bars (gap): the forming bar tells when the next bar really closes.
        self.metrics.misses += 1
        n = st.misses.get(tf, 0)
        st.misses[tf] = n + 1
        forming = self.adapter.forming_bar_open(st.symbol, tf, offset_min, rule)
        if forming is not None and forming + step > due:
            st.due[tf] = forming + step
            st.retry_at.pop(tf, None)
        else:
            st.retry_at[tf] = now + timedelta(seconds=RETRY_S[min(n, len(RETRY_S) - 1)])
        return 0

    # ---- reporting ----------------------------------------------------------------------
    def report(self, now: datetime) -> str:
        s = self.metrics.summary()
        ages = {st.symbol: round(st.tick.age_s, 1) for st in self.symbols.values() if st.tick}
        det = ", ".join(f"{tf} p50 {v['p50']}s p95 {v['p95']}s (n={v['n']})"
                        for tf, v in s["detect_s"].items()) or "none yet"
        return (f"market: poll p50 {s['poll_ms_p50']}ms p95 {s['poll_ms_p95']}ms; "
                f"tick call p95 {s['tick_call_ms_p95']}ms; tick age {ages}; "
                f"bar close->stored {det}; M5 close->decision p50 {s['decide_s']['p50']}s "
                f"p95 {s['decide_s']['p95']}s (n={s['decide_s']['n']}); "
                f"fetches {s['fetches']} misses {s['misses']} "
                f"tick errors {s['tick_errors']}")


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
