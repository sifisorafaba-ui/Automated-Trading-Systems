"""Reuse of per-timeframe frames and analyses between evaluations (redesign Phase 2).

PostgreSQL stays authoritative. Nothing is served on the strength of its age: every `get()`
first reads a fingerprint of the stored bar window and compares it, so a result is reused only
if the bars, the engine version and parameters, and the server-time rule are all unchanged.

The fingerprint covers the newest ANALYSIS_BARS rows: first and last open time, row count, and
the maximum and sum of the row ids. Bars are only ever inserted or deleted, never updated in
place, so a new bar, a filled gap, a deleted bar or a rebuild all change it. (Editing prices
directly in SQL would not: restart the worker after doing that.)

The fingerprint is read before the bars. If another process inserts bars in between, the entry
holds newer data than its key says, and the next `get()` recomputes it.

One instance belongs to one worker process. It is not thread safe.
"""

import time
from dataclasses import dataclass
from datetime import datetime

import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.analysis.engine import MIN_BARS, TechnicalAnalysisEngine
from app.analysis.interfaces import TimeframeAnalysis
from app.domain import Timeframe
from app.market_data.service import load_frame
from app.models import Candle


@dataclass(frozen=True)
class CacheKey:
    first_open: datetime | None
    last_open: datetime | None
    rows: int
    max_id: int | None
    sum_id: int | None
    engine_version: str
    engine_params: str
    server_offset_min: int
    dst_rule: str


@dataclass(frozen=True)
class CacheEntry:
    key: CacheKey
    frame: pd.DataFrame
    analysis: TimeframeAnalysis | None      # None: fewer than MIN_BARS bars


def window_fingerprint(db: Session, broker_symbol_id: int, tf: Timeframe, bars: int) -> tuple:
    w = (select(Candle.id, Candle.open_time)
         .where(Candle.broker_symbol_id == broker_symbol_id, Candle.timeframe == tf)
         .order_by(Candle.open_time.desc()).limit(bars).subquery())
    first, last, rows, max_id, sum_id = db.execute(
        select(func.min(w.c.open_time), func.max(w.c.open_time), func.count(),
               func.max(w.c.id), func.sum(w.c.id))).one()
    return first, last, rows, max_id, int(sum_id) if sum_id is not None else None


class AnalysisCache:
    def __init__(self, bars: int):
        self.bars = bars
        self._entries: dict[tuple[int, Timeframe], CacheEntry] = {}
        self.hits = 0
        self.recomputed: dict[str, int] = {}
        self.compute_ms = 0.0

    def get(self, db: Session, broker_symbol_id: int, tf: Timeframe,
            engine: TechnicalAnalysisEngine, server_offset_min: int,
            dst_rule: str) -> tuple[pd.DataFrame, TimeframeAnalysis | None]:
        key = CacheKey(*window_fingerprint(db, broker_symbol_id, tf, self.bars),
                       engine.version, engine.params_key, server_offset_min, dst_rule)
        slot = (broker_symbol_id, tf)
        entry = self._entries.get(slot)
        if entry is None or entry.key != key:
            self._entries.pop(slot, None)       # a failure below must not leave the old result
            t0 = time.perf_counter()
            frame = load_frame(db, broker_symbol_id, tf, self.bars)
            analysis = (engine.analyze(frame, tf, server_offset_min, dst_rule)
                        if len(frame) >= MIN_BARS else None)
            entry = self._entries[slot] = CacheEntry(key, frame, analysis)
            self.compute_ms += (time.perf_counter() - t0) * 1000
            self.recomputed[tf.value] = self.recomputed.get(tf.value, 0) + 1
        else:
            self.hits += 1
        # Copy-on-write (pandas 3): a caller changing its frame cannot change the cached one.
        return entry.frame.copy(deep=False), entry.analysis

    def report(self) -> str:
        n = sum(self.recomputed.values())
        return (f"analysis: reused {self.hits}, recomputed {n} {self.recomputed}, "
                f"compute total {self.compute_ms:.0f}ms")
