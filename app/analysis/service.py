"""Run the analysis engine on stored bars and persist results.

    python -m app.analysis.service            # analyse every mapped symbol/timeframe now

Results go to market_analysis (one row per symbol/timeframe/bar/engine version, never
rewritten) and support_resistance (current zones for each symbol/timeframe, replaced on each
run; the full zone list is also kept inside each market_analysis snapshot).
"""

import dataclasses
import logging
import sys
from datetime import UTC, datetime
from decimal import Decimal

import pandas as pd
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.analysis.cache import AnalysisCache
from app.analysis.engine import MIN_BARS, InsufficientData, TechnicalAnalysisEngine
from app.analysis.interfaces import TimeframeAnalysis
from app.domain import Timeframe
from app.market_data.servertime import rule_for
from app.market_data.service import load_frame
from app.models import (
    BrokerSymbol,
    Candle,
    MarketAnalysis,
    StrategySetting,
    SupportResistanceZone,
    TradingAccount,
)

log = logging.getLogger(__name__)

ANALYSIS_BARS = 1500  # enough for EMA200 to settle and for zones/structure context


def engine_from_db(db: Session) -> TechnicalAnalysisEngine:
    """Engine parameters come from the latest mtf_price_action strategy version."""
    strat = db.scalar(select(StrategySetting).where(StrategySetting.name == "mtf_price_action")
                      .order_by(StrategySetting.version.desc()))
    return TechnicalAnalysisEngine(strat.parameters if strat else None)


def _jsonable(obj):
    if dataclasses.is_dataclass(obj):
        return {f.name: _jsonable(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, list | tuple):
        return [_jsonable(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, pd.Timestamp):
        return obj.isoformat()
    if hasattr(obj, "value"):  # enums
        return obj.value
    return obj


def snapshot(a: TimeframeAnalysis) -> dict:
    return _jsonable(a)


def _utc(dt: datetime) -> datetime:
    """SQLite returns naive datetimes; PostgreSQL returns aware ones. Normalise to aware UTC."""
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _dec(x: float | None, digits: int) -> Decimal | None:
    return None if x is None else Decimal(str(round(x, digits)))


def store(db: Session, bs: BrokerSymbol, a: TimeframeAnalysis) -> MarketAnalysis:
    digits = bs.digits if bs.digits is not None else 5
    ind = a.indicators
    row = MarketAnalysis(
        broker_symbol_id=bs.id, timeframe=a.timeframe, as_of=a.as_of.to_pydatetime(),
        analyzer_version=a.analyzer_version, bias=a.bias, structure=a.structure,
        last_bos_price=_dec(a.last_bos.level, digits) if a.last_bos else None,
        last_choch_price=_dec(a.last_choch.level, digits) if a.last_choch else None,
        swing_high=_dec(a.swing_high.price, digits) if a.swing_high else None,
        swing_low=_dec(a.swing_low.price, digits) if a.swing_low else None,
        ema20=_dec(ind.get("ema20"), digits), ema50=_dec(ind.get("ema50"), digits),
        ema200=_dec(ind.get("ema200"), digits), rsi14=_dec(ind.get("rsi14"), 2),
        atr14=_dec(ind.get("atr14"), digits), macd=_dec(ind.get("macd"), digits),
        macd_signal=_dec(ind.get("macd_signal"), digits), patterns=list(a.patterns),
        snapshot=snapshot(a))
    db.add(row)

    db.execute(delete(SupportResistanceZone).where(
        SupportResistanceZone.broker_symbol_id == bs.id,
        SupportResistanceZone.timeframe == a.timeframe))
    for z in a.zones:
        db.add(SupportResistanceZone(
            broker_symbol_id=bs.id, timeframe=a.timeframe, zone_type=z.zone_type,
            source=z.source, price_low=_dec(z.price_low, digits),
            price_high=_dec(z.price_high, digits), strength=z.strength,
            first_seen_at=z.first_seen.to_pydatetime(),
            last_tested_at=z.last_touched.to_pydatetime() if z.last_touched is not None else None,
            broken_at=z.broken_at.to_pydatetime() if z.broken_at is not None else None,
            retested_at=z.retested_at.to_pydatetime() if z.retested_at is not None else None,
            is_active=True))
    db.flush()
    return row


def analyze_if_stale(db: Session, bs: BrokerSymbol, tf: Timeframe, server_offset_min: int,
                     dst_rule: str, engine: TechnicalAnalysisEngine,
                     cache: AnalysisCache | None = None) -> MarketAnalysis | None:
    """Analyse when the newest bar has no analysis yet for this engine version. With a cache,
    the result is kept for the strategy evaluation that follows."""
    last_bar = db.scalar(select(func.max(Candle.open_time)).where(
        Candle.broker_symbol_id == bs.id, Candle.timeframe == tf))
    if last_bar is None:
        return None
    last_done = db.scalar(select(func.max(MarketAnalysis.as_of)).where(
        MarketAnalysis.broker_symbol_id == bs.id, MarketAnalysis.timeframe == tf,
        MarketAnalysis.analyzer_version == engine.version))
    if last_done is not None and _utc(last_done) >= _utc(last_bar):
        return None
    if cache is not None:
        _, a = cache.get(db, bs.id, tf, engine, server_offset_min, dst_rule)
        return store(db, bs, a) if a is not None else None
    df = load_frame(db, bs.id, tf, ANALYSIS_BARS)
    if len(df) < MIN_BARS:
        return None
    try:
        a = engine.analyze(df, tf, server_offset_min, dst_rule)
    except InsufficientData:
        return None
    return store(db, bs, a)


def run_all(db: Session) -> int:
    engine = engine_from_db(db)
    n = 0
    for bs, acc in db.execute(select(BrokerSymbol, TradingAccount).join(TradingAccount)).all():
        for tf in Timeframe:
            if analyze_if_stale(db, bs, tf, acc.server_utc_offset_min or 0,
                                rule_for(acc.broker), engine):
                n += 1
        db.commit()
    return n


if __name__ == "__main__":
    from app.db.session import SessionLocal

    logging.basicConfig(level=logging.INFO)
    with SessionLocal() as session:
        print(f"analyses stored: {run_all(session)}")
    sys.exit(0)
