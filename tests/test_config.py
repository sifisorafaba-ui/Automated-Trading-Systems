import pytest
from pydantic import ValidationError

from app.core.config import Settings, TradingMode


def make(**kw) -> Settings:
    return Settings(_env_file=None, **kw)


def test_defaults_are_safe():
    s = make()
    assert s.trading_enabled is False
    assert s.trading_mode is TradingMode.DEMO
    assert s.live_trading_allowed is False
    assert s.risk_per_trade_pct == 1.0
    assert s.max_combined_open_risk_pct == 2.0


def test_live_mode_requires_explicit_allow():
    with pytest.raises(ValidationError, match="LIVE_TRADING_ALLOWED"):
        make(trading_mode="live")
    assert make(trading_mode="live", live_trading_allowed=True).trading_mode is TradingMode.LIVE


@pytest.mark.parametrize(
    "kw",
    [
        {"risk_per_trade_pct": 0},
        {"risk_per_trade_pct": 10},
        {"risk_per_trade_pct": 3, "max_combined_open_risk_pct": 2},
        {"max_daily_loss_pct": 15, "max_drawdown_pct": 10},
        {"max_consecutive_losses": 0},
    ],
)
def test_inconsistent_risk_limits_rejected(kw):
    with pytest.raises(ValidationError):
        make(**kw)
