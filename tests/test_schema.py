from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.db.seed import seed
from app.domain import (
    Bias,
    BrokerCode,
    CanonicalInstrument,
    Direction,
    Timeframe,
    TradeEventType,
    TradeStatus,
)
from app.models import (
    Broker,
    BrokerSymbol,
    Instrument,
    MarketAnalysis,
    RiskSetting,
    StrategySetting,
    Trade,
    TradeEvent,
    TradingAccount,
    TradingControl,
    TradingSignal,
)
from app.services.reporting import performance

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


@pytest.fixture()
def world(db):
    """An Exness demo account with XAUUSDm mapped to Gold, plus a confirmed BUY signal."""
    broker = db.scalar(select(Broker).where(Broker.code == BrokerCode.EXNESS))
    gold = db.scalar(select(Instrument).where(Instrument.code == CanonicalInstrument.XAUUSD))
    strategy = db.scalar(select(StrategySetting))
    acct = TradingAccount(broker=broker, label="Exness demo", login=12345678,
                          server="Exness-MT5Trial", currency="ZAR")
    sym = BrokerSymbol(account=acct, instrument=gold, symbol="XAUUSDm",
                       volume_min=Decimal("0.01"), volume_step=Decimal("0.01"))
    db.add_all([acct, sym])
    db.flush()
    analysis = MarketAnalysis(broker_symbol_id=sym.id, timeframe=Timeframe.H1, as_of=NOW,
                              analyzer_version="0.1", bias=Bias.BULLISH, structure="HH_HL")
    signal = TradingSignal(
        signal_uid="mtf_price_action:1:XAUUSDm:BUY:2026-12-11T12:00",
        strategy=strategy, account_id=acct.id, instrument_id=gold.id, broker_symbol_id=sym.id,
        direction=Direction.BUY, setup_type="bos_retest", trigger_timeframe=Timeframe.M5,
        trigger_bar_time=NOW, d1_bias=Bias.BULLISH, h4_bias=Bias.BULLISH, h1_bias=Bias.BULLISH,
        m15_setup_confirmed=True, m5_entry_confirmed=True,
        entry_price=Decimal("2650.00"), stop_loss=Decimal("2640.00"),
        take_profit=Decimal("2670.00"), risk_reward=Decimal("2.0"),
    )
    signal.analyses.append(analysis)
    db.add_all([analysis, signal])
    db.commit()
    return {"acct": acct, "sym": sym, "gold": gold, "signal": signal, "broker": broker}


def trade_for(w, **overrides) -> Trade:
    fields = dict(
        account_id=w["acct"].id, broker_id=w["broker"].id, instrument_id=w["gold"].id,
        broker_symbol_id=w["sym"].id, signal_id=w["signal"].id, direction=Direction.BUY,
        volume=Decimal("0.10"), requested_price=Decimal("2650.00"),
        stop_loss=Decimal("2640.00"), initial_stop_loss=Decimal("2640.00"),
        take_profit=Decimal("2670.00"), planned_risk_amount=Decimal("1000.00"),
        planned_risk_pct=Decimal("1.0"),
    )
    fields.update(overrides)
    return Trade(**fields)


def test_seed_is_idempotent_and_safe(db):
    seed(db)
    seed(db)
    assert db.scalar(select(func.count()).select_from(Broker)) == 2
    assert db.scalar(select(func.count()).select_from(Instrument)) == 3
    ctl = db.get(TradingControl, 1)
    assert not ctl.auto_trading_enabled and not ctl.emergency_stop_active
    risk = db.scalar(select(RiskSetting).where(RiskSetting.scope == "portfolio"))
    assert risk.risk_per_trade_pct == Decimal("1.0") and risk.approved is False
    assert db.scalar(select(StrategySetting)).is_active is False


def test_symbols_and_trading_switches_default_off(world):
    assert world["acct"].trading_enabled is False
    assert world["sym"].trading_enabled is False


def test_full_trade_lifecycle_links(db, world):
    t = trade_for(world, status=TradeStatus.OPEN, broker_position_ticket=987654321,
                  fill_price=Decimal("2650.20"), opened_at=NOW, stop_verified_at=NOW)
    t.events.append(TradeEvent(event_type=TradeEventType.FILLED, broker_retcode=10009,
                               price=Decimal("2650.20"), payload={"request": {}}))
    t.events.append(TradeEvent(event_type=TradeEventType.STOP_VERIFIED,
                               new_stop_loss=Decimal("2640.00")))
    db.add(t)
    db.commit()
    assert [e.event_type for e in t.events] == [TradeEventType.FILLED,
                                                 TradeEventType.STOP_VERIFIED]
    assert world["signal"].analyses[0].structure == "HH_HL"


def test_trade_without_stop_loss_rejected(db, world):
    db.add(trade_for(world, stop_loss=None))
    with pytest.raises(IntegrityError):
        db.commit()


@pytest.mark.parametrize(
    "direction,sl",
    [(Direction.BUY, Decimal("2660.00")), (Direction.SELL, Decimal("2640.00"))],
)
def test_stop_loss_on_wrong_side_rejected(db, world, direction, sl):
    db.add(trade_for(world, direction=direction, stop_loss=sl, initial_stop_loss=sl,
                     take_profit=None))
    with pytest.raises(IntegrityError):
        db.commit()


def test_signal_cannot_open_two_trades_on_same_account(db, world):
    db.add(trade_for(world))
    db.commit()
    db.add(trade_for(world))
    with pytest.raises(IntegrityError):
        db.commit()


def test_duplicate_signal_uid_rejected(db, world):
    s = world["signal"]
    dup = TradingSignal(
        signal_uid=s.signal_uid, strategy_setting_id=s.strategy_setting_id,
        account_id=s.account_id, instrument_id=s.instrument_id,
        broker_symbol_id=s.broker_symbol_id, direction=s.direction, setup_type=s.setup_type,
        trigger_timeframe=s.trigger_timeframe, trigger_bar_time=s.trigger_bar_time,
        d1_bias=s.d1_bias, h4_bias=s.h4_bias, h1_bias=s.h1_bias,
        entry_price=s.entry_price, stop_loss=s.stop_loss,
    )
    db.add(dup)
    with pytest.raises(IntegrityError):
        db.commit()


def test_performance_summary(db, world):
    db.add_all([
        trade_for(world, status=TradeStatus.CLOSED, realized_pnl=Decimal("2000"),
                  r_multiple=Decimal("2.0")),
        trade_for(world, signal_id=None, status=TradeStatus.CLOSED,
                  realized_pnl=Decimal("-1000"), r_multiple=Decimal("-1.0")),
        trade_for(world, signal_id=None, status=TradeStatus.OPEN),
    ])
    db.commit()
    p = performance(db, account_id=world["acct"].id)
    assert (p.total_trades, p.wins, p.losses) == (2, 1, 1)
    assert p.win_rate == Decimal("0.5")
    assert p.total_pnl == Decimal("1000")
    assert p.avg_r_multiple == Decimal("0.50")
