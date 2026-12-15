"""Idempotent reference data: brokers, instruments, global controls, default limits and the
initial (inactive) strategy version. Run with:  python -m app.db.seed
"""

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.domain import BrokerCode, CanonicalInstrument
from app.market_data.servertime import DEFAULT_RULES
from app.models import (
    Broker,
    Instrument,
    RiskSetting,
    StrategyControl,
    StrategySetting,
    TradingControl,
)

BROKERS = {BrokerCode.RCG: "RCG Markets", BrokerCode.EXNESS: "Exness"}
INSTRUMENTS = {
    CanonicalInstrument.XAUUSD: ("Gold vs US Dollar", "metal"),
    CanonicalInstrument.US30: ("Dow Jones 30 index CFD", "index"),
    CanonicalInstrument.NAS100: ("Nasdaq 100 index CFD", "index"),
}

DEFAULT_STRATEGY_PARAMETERS = {
    "higher_timeframes": ["D1", "H4", "H1"],
    "entry_timeframes": ["M15", "M5"],
    "require_htf_alignment": True,  # D1/H4/H1 must agree, else no-trade
    "use_completed_candles_only": True,
    "swing_lookback": 3,
    "ema_periods": [20, 50, 200],
    "rsi_period": 14,
    "atr_period": 14,
    "atr_stop_buffer_mult": 0.25,
    "risk_reward_targets": [2.0, 3.0],
    "indicators_are_confirmation_only": True,
}
DEFAULT_TRADE_MANAGEMENT = {
    "break_even": {"enabled": False, "trigger_r": 1.0, "offset_points": 0},
    "trailing_stop": {"enabled": False, "mode": "atr", "atr_mult": 1.5},
    "partial_close": {"enabled": False, "at_r": 1.0, "fraction": 0.5},
    "time_exit": {"enabled": False, "max_hours": None},
}


def seed(db: Session, settings: Settings | None = None) -> None:
    s = settings or get_settings()

    for code, name in BROKERS.items():
        if not db.scalar(select(Broker).where(Broker.code == code)):
            db.add(Broker(code=code, name=name,
                          adapter_config={"server_dst": DEFAULT_RULES[code.value]}))

    for code, (desc, asset_class) in INSTRUMENTS.items():
        if not db.scalar(select(Instrument).where(Instrument.code == code)):
            db.add(Instrument(code=code, description=desc, asset_class=asset_class))

    if not db.get(TradingControl, 1):
        db.add(TradingControl(id=1, auto_trading_enabled=False, emergency_stop_active=False))

    if not db.scalar(select(RiskSetting).where(RiskSetting.scope == "portfolio")):
        db.add(
            RiskSetting(
                scope="portfolio",
                version=1,
                approved=False,  # provisional values; operator must approve before Phase 6
                risk_per_trade_pct=Decimal(str(s.risk_per_trade_pct)),
                max_daily_loss_pct=Decimal(str(s.max_daily_loss_pct)),
                max_drawdown_pct=Decimal(str(s.max_drawdown_pct)),
                max_combined_open_risk_pct=Decimal(str(s.max_combined_open_risk_pct)),
                max_open_trades=s.max_open_trades,
                max_trades_per_instrument=s.max_trades_per_instrument,
                max_consecutive_losses=s.max_consecutive_losses,
                min_risk_reward=Decimal(str(s.min_risk_reward)),
                news_blackout_before_min=s.news_blackout_before_min,
                news_blackout_after_min=s.news_blackout_after_min,
                changed_by="seed",
            )
        )

    if not db.scalar(select(StrategySetting).where(StrategySetting.name == "mtf_price_action")):
        db.add(
            StrategySetting(
                name="mtf_price_action",
                version=1,
                description="D1/H4/H1 bias + M15 setup + M5 trigger. Not yet implemented/tested.",
                parameters=DEFAULT_STRATEGY_PARAMETERS,
                trade_management=DEFAULT_TRADE_MANAGEMENT,
                is_active=False,
            )
        )
    if not db.get(StrategyControl, "mtf_price_action"):
        # On: the global controls (off by default) decide whether anything trades at all.
        db.add(StrategyControl(name="mtf_price_action", trading_enabled=True, updated_by="seed"))

    db.commit()


if __name__ == "__main__":
    from app.db.session import SessionLocal

    with SessionLocal() as session:
        seed(session)
    print("Seed complete.")
