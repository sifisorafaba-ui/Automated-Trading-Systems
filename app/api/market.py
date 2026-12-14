"""Market data, analysis, data quality and sessions."""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.domain import CanonicalInstrument, Timeframe
from app.market_data.servertime import rule_for
from app.market_data.service import is_fresh, load_frame, quality_report
from app.market_data.sessions import active_sessions
from app.models import BrokerSymbol, Instrument, MarketAnalysis, TradingAccount

router = APIRouter(prefix="/market", tags=["market"])


def _symbol(db: Session, account_id: int,
            instrument: CanonicalInstrument) -> tuple[BrokerSymbol, TradingAccount]:
    row = db.execute(
        select(BrokerSymbol, TradingAccount).join(TradingAccount).join(Instrument)
        .where(BrokerSymbol.account_id == account_id, Instrument.code == instrument)).first()
    if row is None:
        raise HTTPException(404, "no symbol mapped for this account/instrument")
    return row[0], row[1]


@router.get("/sessions")
def sessions():
    now = datetime.now(UTC)
    return {"now_utc": now.isoformat(), "active": active_sessions(now)}


@router.get("/{account_id}/{instrument}/candles")
def candles(account_id: int, instrument: CanonicalInstrument,
            timeframe: Timeframe = Query(Timeframe.H1),
            limit: int = Query(300, ge=1, le=5000), db: Session = Depends(get_db)):
    bs, _ = _symbol(db, account_id, instrument)
    df = load_frame(db, bs.id, timeframe, limit)
    return {
        "symbol": bs.symbol, "timeframe": timeframe.value,
        "bars": [{"time": t.isoformat(), "open": r.open, "high": r.high, "low": r.low,
                  "close": r.close, "tick_volume": int(r.tick_volume)}
                 for t, r in df.iterrows()],
    }


@router.get("/{account_id}/{instrument}/analysis")
def analysis(account_id: int, instrument: CanonicalInstrument,
             db: Session = Depends(get_db)):
    """Latest analysis for each timeframe, with zones, recent structure events and swings."""
    bs, acc = _symbol(db, account_id, instrument)
    now = datetime.now(UTC)
    out = {}
    for tf in Timeframe:
        row = db.scalar(select(MarketAnalysis).where(
            MarketAnalysis.broker_symbol_id == bs.id, MarketAnalysis.timeframe == tf)
            .order_by(MarketAnalysis.as_of.desc(), MarketAnalysis.id.desc()).limit(1))
        if row is None:
            out[tf.value] = None
            continue
        snap = row.snapshot or {}
        out[tf.value] = {
            "as_of": snap.get("as_of"),
            "fresh": is_fresh(row.as_of, tf, now, server_offset_min=acc.server_utc_offset_min or 0,
                              dst_rule=rule_for(acc.broker)),
            "analyzer_version": row.analyzer_version, "close": snap.get("close"),
            "bias": row.bias.value, "trend": snap.get("trend"), "structure": row.structure,
            "indicators": snap.get("indicators"), "patterns": row.patterns,
            "last_bos": snap.get("last_bos"), "last_choch": snap.get("last_choch"),
            "events": (snap.get("events") or [])[-5:], "swings": (snap.get("swings") or [])[-6:],
            "zones": snap.get("zones"), "notes": snap.get("notes"),
        }
    return {"symbol": bs.symbol, "timeframes": out}


@router.get("/{account_id}/{instrument}/quality")
def quality(account_id: int, instrument: CanonicalInstrument,
            timeframe: Timeframe = Query(Timeframe.H1), db: Session = Depends(get_db)):
    bs, acc = _symbol(db, account_id, instrument)
    df = load_frame(db, bs.id, timeframe)
    rep = quality_report(df, timeframe, acc.server_utc_offset_min or 0, rule_for(acc.broker))
    return {
        "symbol": bs.symbol, "timeframe": timeframe.value, "ok": rep.ok, "bars": rep.bars,
        "first": rep.first.isoformat() if rep.first else None,
        "last": rep.last.isoformat() if rep.last else None,
        "fresh": is_fresh(rep.last, timeframe, datetime.now(UTC),
                          server_offset_min=acc.server_utc_offset_min or 0,
                          dst_rule=rule_for(acc.broker)),
        "gaps_by_kind": {k: sum(g.kind == k for g in rep.gaps)
                         for k in ("weekend", "session_break", "suspicious")},
        "suspicious_gaps": [{"after": g.start.isoformat(), "before": g.end.isoformat(),
                             "missing_bars": g.missing_bars} for g in rep.suspicious_gaps],
        "invalid_bars": [{"time": t.isoformat(), "problem": p} for t, p in rep.invalid_bars],
        "misaligned": rep.misaligned,
        "spikes": [t.isoformat() for t in rep.spikes],
    }
