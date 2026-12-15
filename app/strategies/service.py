"""Run the strategy for a symbol and record the outcome.

* CONFIRMED signals and REJECTED ones (setup + trigger found, but a level check failed) are
  stored in trading_signals with the full decision snapshot and links to the market_analysis
  rows behind them. Routine no-trade decisions are not stored; the worker audits a symbol's
  decision only when its reason changes, and GET /strategy/... shows the live decision.
* signal_uid = "a<account>:" + the strategy's uid, so one setup gives at most one signal per
  account however often it is re-evaluated.
* A CONFIRMED signal not acted on within SIGNAL_TTL expires; a newer one for the same
  account and symbol supersedes it.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.analysis.cache import AnalysisCache
from app.analysis.mtf import MultiTimeframeEngine, build_view
from app.analysis.service import ANALYSIS_BARS, engine_from_db, store
from app.domain import AuditCategory, Severity, SignalStatus, Timeframe
from app.market_data.servertime import rule_for
from app.market_data.service import load_frame
from app.models import (
    BrokerSymbol,
    MarketAnalysis,
    RiskSetting,
    StrategySetting,
    TradingAccount,
    TradingSignal,
)
from app.services.reporting import audit
from app.strategies.interfaces import (
    NoTrade,
    SignalCandidate,
    SymbolContext,
    opportunity_key,
)
from app.strategies.mtf_price_action import NAME, MtfPriceActionStrategy

SIGNAL_TTL = timedelta(minutes=10)


@dataclass
class Evaluation:
    decision: SignalCandidate | NoTrade
    view: object
    strategy_setting_id: int | None


def strategy_from_db(db: Session) -> tuple[MtfPriceActionStrategy, int | None]:
    row = db.scalar(select(StrategySetting).where(StrategySetting.name == NAME)
                    .order_by(StrategySetting.version.desc()))
    if row is None:
        return MtfPriceActionStrategy(), None
    return MtfPriceActionStrategy(row.version, row.parameters), row.id


def min_risk_reward(db: Session):
    row = db.scalar(select(RiskSetting).where(RiskSetting.scope == "portfolio",
                                              RiskSetting.is_active)
                    .order_by(RiskSetting.version.desc()))
    return row.min_risk_reward if row else None


def evaluate(db: Session, bs: BrokerSymbol, account: TradingAccount,
             now: datetime | None = None, cache: AnalysisCache | None = None) -> Evaluation:
    """Evaluate on the stored bars. `cache` only avoids repeating work for timeframes whose
    bars have not changed; without it every timeframe is loaded and analysed again."""
    now = now or datetime.now(UTC)
    offset, rule = account.server_utc_offset_min or 0, rule_for(account.broker)
    engine = engine_from_db(db)
    analyses = {}
    if cache is None:
        frames = {tf: load_frame(db, bs.id, tf, ANALYSIS_BARS) for tf in Timeframe}
    else:
        frames = {}
        for tf in Timeframe:
            frames[tf], analyses[tf] = cache.get(db, bs.id, tf, engine, offset, rule)
    short = [tf.value for tf, df in frames.items() if len(df) < 50]
    strategy, setting_id = strategy_from_db(db)
    if short:
        return Evaluation(NoTrade("insufficient_data", "data", {"short": short}), None,
                          setting_id)
    mode = strategy.p["htf_alignment"]
    view = (build_view(analyses, frames, mode) if cache is not None
            else MultiTimeframeEngine(engine, mode, offset, rule).analyze(frames))
    ctx = SymbolContext(symbol=bs.symbol, digits=bs.digits if bs.digits is not None else 5,
                        stops_level_points=bs.stops_level_points or 0,
                        server_offset_min=offset, dst_rule=rule,
                        **({"min_risk_reward": rr} if (rr := min_risk_reward(db)) else {}))
    decision = strategy.evaluate(view, ctx, now)
    if isinstance(decision, SignalCandidate):
        # Volatility context for the audit trail; the blackout itself is a risk gate.
        from app.news.service import context as news_context
        from app.risk.engine import active_limits
        lim = active_limits(db, account.id)
        decision.decision_inputs["news"] = news_context(
            db, bs.instrument.code.value, now, lim.news_blackout_before_min if lim else 30,
            lim.news_blackout_after_min if lim else 30)
    return Evaluation(decision, view, setting_id)


def record(db: Session, bs: BrokerSymbol, account: TradingAccount, ev: Evaluation,
           source: str = "strategy") -> TradingSignal | None:
    """Store a SignalCandidate (confirmed or rejected) once. NoTrade -> None."""
    cand = ev.decision
    if not isinstance(cand, SignalCandidate):
        return None
    uid = f"a{account.id}:{cand.signal_uid}"
    if db.scalar(select(TradingSignal.id).where(TradingSignal.signal_uid == uid)):
        return None
    status = SignalStatus.REJECTED if cand.rejection_reason else SignalStatus.CONFIRMED
    a = ev.view.by_timeframe
    sig = TradingSignal(
        signal_uid=uid, opportunity_key=opportunity_key(
            bs.symbol, cand.direction.value, cand.setup_type, cand.setup_time),
        strategy_setting_id=ev.strategy_setting_id, account_id=account.id,
        instrument_id=bs.instrument_id, broker_symbol_id=bs.id, direction=cand.direction,
        setup_type=cand.setup_type, trigger_timeframe=cand.trigger_timeframe,
        trigger_bar_time=cand.trigger_bar_time, d1_bias=a[Timeframe.D1].bias,
        h4_bias=a[Timeframe.H4].bias, h1_bias=a[Timeframe.H1].bias,
        m15_setup_confirmed=cand.m15_setup_confirmed, m5_entry_confirmed=cand.m5_entry_confirmed,
        entry_price=cand.entry_price, stop_loss=cand.stop_loss, take_profit=cand.take_profit,
        risk_reward=cand.risk_reward, score=cand.score, status=status,
        rejection_reason=(cand.rejection_reason or "")[:200] or None,
        decision_inputs=cand.decision_inputs)
    for analysis in a.values():
        sig.analyses.append(_analysis_row(db, bs, analysis))
    if status is SignalStatus.CONFIRMED:
        db.execute(update(TradingSignal).where(
            TradingSignal.account_id == account.id, TradingSignal.broker_symbol_id == bs.id,
            TradingSignal.status == SignalStatus.CONFIRMED).values(status=SignalStatus.EXPIRED))
    db.add(sig)
    db.flush()
    verb = "rejected" if cand.rejection_reason else "confirmed"
    audit(db, AuditCategory.SIGNAL, source, f"signal_{verb}",
          f"{cand.direction.value} {bs.symbol} {cand.setup_type}: entry {cand.entry_price}, "
          f"stop {cand.stop_loss}, target {cand.take_profit}, R:R {cand.risk_reward}"
          + (f" - {cand.rejection_reason}" if cand.rejection_reason else ""),
          Severity.INFO if status is SignalStatus.CONFIRMED else Severity.WARNING,
          account_id=account.id, signal_id=sig.id)
    return sig


def _analysis_row(db: Session, bs: BrokerSymbol, analysis) -> MarketAnalysis:
    """The stored market_analysis row for this exact analysis, storing it if missing."""
    row = db.scalar(select(MarketAnalysis).where(
        MarketAnalysis.broker_symbol_id == bs.id, MarketAnalysis.timeframe == analysis.timeframe,
        MarketAnalysis.analyzer_version == analysis.analyzer_version,
        MarketAnalysis.as_of == analysis.as_of.to_pydatetime()))
    return row or store(db, bs, analysis)


def expire_stale(db: Session, now: datetime) -> int:
    """CONFIRMED signals older than SIGNAL_TTL after their trigger bar closed -> EXPIRED."""
    cutoff = now - SIGNAL_TTL - timedelta(minutes=5)
    res = db.execute(update(TradingSignal).where(
        TradingSignal.status == SignalStatus.CONFIRMED,
        TradingSignal.trigger_bar_time < cutoff).values(status=SignalStatus.EXPIRED))
    return res.rowcount or 0


def describe(decision: SignalCandidate | NoTrade) -> str:
    if isinstance(decision, NoTrade):
        return decision.reason
    return "signal_rejected" if decision.rejection_reason else "signal_confirmed"
