"""Phase 7 failure drills: both brokers' complete workers against simulated terminals.

Every drill goes through the real path (tick -> new bar -> strategy -> risk -> order -> monitor).
Only the strategy's answer is scripted, so a signal appears exactly when the drill needs one.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

import tests.test_worker as tw
from app.domain import (
    BrokerCode,
    ConnectionStatus,
    Direction,
    NewsImpact,
    ReservationStatus,
    Timeframe,
    TradeStatus,
)
from app.models import (
    AuditEvent,
    NewsEvent,
    RiskDecision,
    RiskReservation,
    Trade,
    TradingAccount,
    TradingSignal,
)
from app.strategies.interfaces import NoTrade, SignalCandidate
from app.strategies.mtf_price_action import MtfPriceActionStrategy
from tests.fake_mt5 import FakeBroker, sym
from tests.test_risk_engine import go_live

GOLD = {"RCG": "XAUUSD", "EXNESS": "XAUUSDm"}


class Rig:
    """Two brokers, two workers, one clock."""

    def __init__(self, db, monkeypatch, start=None):
        on = tw.SETTINGS.model_copy(update={"trading_enabled": True, "order_verify_delay_s": 0})
        monkeypatch.setattr(tw, "SETTINGS", on)
        self.db, self.plan = db, {}
        kw = {"now": start} if start else {}
        self.fake = {
            "RCG": FakeBroker(company="RCG Markets (Pty) Ltd", login=555001,
                              server="RCGMarkets-Demo",
                              symbols=[sym("XAUUSD"), sym("US30.cash"), sym("NAS100.cash")], **kw),
            "EXNESS": FakeBroker(server_offset_min=0, **kw)}
        self.worker = {b: tw.make_worker(BrokerCode(b), f) for b, f in self.fake.items()}

        def evaluate(_self, view, ctx, now, parameters=None):
            side = self.plan.pop(ctx.symbol, None)
            return self._candidate(side, ctx, now) if side else NoTrade("no_m15_setup", "setup")
        monkeypatch.setattr(MtfPriceActionStrategy, "evaluate", evaluate)
        for w in self.worker.values():
            assert w.tick() is ConnectionStatus.CONNECTED
        go_live(db)
        db.commit()

    @staticmethod
    def _candidate(side, ctx, now):
        bar = now.replace(second=0, microsecond=0) - timedelta(minutes=now.minute % 5 + 5)
        buy = side is Direction.BUY
        px = [D(x) for x in (("2650.40", "2640", "2680") if buy else ("2650.10", "2660", "2620"))]
        return SignalCandidate(
            signal_uid=f"drill:{ctx.symbol}:{side.value}:{bar:%Y%m%dT%H%M}", direction=side,
            setup_type="bos_retest", setup_time=bar, trigger_timeframe=Timeframe.M5,
            trigger_bar_time=bar, entry_price=px[0], stop_loss=px[1], take_profit=px[2],
            risk_reward=D("2.8"), m15_setup_confirmed=True, m5_entry_confirmed=True)

    def tick(self, seconds=15, only=None):
        for f in self.fake.values():
            f.now += timedelta(seconds=seconds)
        return {b: w.tick() for b, w in self.worker.items() if only in (None, b)}

    def signal(self, broker="EXNESS", side=Direction.BUY, symbol=None):
        """A signal on the next 5-minute bar of one broker."""
        self.plan[symbol or GOLD[broker]] = side
        self.tick(300)
        self.db.expire_all()
        return self.last(TradingSignal)

    def last(self, model):
        self.db.rollback()
        self.db.expire_all()
        return self.db.scalar(select(model).order_by(model.id.desc()).limit(1))

    def entries(self, broker="EXNESS"):
        return [r for r in self.fake[broker].sent if r["action"] == 1 and "position" not in r]

    def actions(self, action):
        self.db.rollback()
        return self.db.scalar(select(func.count()).select_from(AuditEvent).where(
            AuditEvent.action == action))


@pytest.fixture()
def rig(db, monkeypatch):
    return Rig(db, monkeypatch)


def refused(rig, word, broker="EXNESS"):
    s = rig.last(TradingSignal)
    assert s.status.value == "rejected" and word in s.rejection_reason, s.rejection_reason
    assert rig.entries(broker) == []


def test_a_signal_becomes_a_protected_trade(rig):
    """The rig itself: without a failure the whole path works on either broker."""
    for b in ("EXNESS", "RCG"):
        rig.signal(b, symbol=None if b == "EXNESS" else "US30.cash")
        t = rig.last(Trade)
        assert t.status is TradeStatus.OPEN and t.stop_verified_at and len(rig.entries(b)) == 1


def test_disconnect_with_an_open_trade(rig):
    rig.signal()
    f, t = rig.fake["EXNESS"], rig.last(Trade)
    f.terminal_connected = False
    for _ in range(3):
        st = rig.tick(60)
        assert st["EXNESS"] is ConnectionStatus.DISCONNECTED
        assert st["RCG"] is ConnectionStatus.CONNECTED
    assert rig.last(Trade).status is TradeStatus.OPEN                 # nothing assumed
    # someone removed the stop while we were blind
    tk = t.broker_position_ticket
    f.open_positions[tk] = f.open_positions[tk]._replace(sl=0.0)
    f.terminal_connected = True
    assert rig.tick(60)["EXNESS"] is ConnectionStatus.CONNECTED
    assert f.open_positions[tk].sl == 2640.0 and len(rig.entries()) == 1


def test_position_closed_while_disconnected(rig):
    rig.signal()
    f, t = rig.fake["EXNESS"], rig.last(Trade)
    f.terminal_connected = False
    rig.tick(60)
    f.close(t.broker_position_ticket, 2640.0, reason=4)
    f.terminal_connected = True
    rig.tick(60)
    t = rig.last(Trade)
    assert t.status is TradeStatus.CLOSED and t.close_reason == "stop_loss" and t.realized_pnl < 0
    assert rig.last(RiskReservation).status is ReservationStatus.RELEASED


def test_stale_feed_blocks_entries(rig):
    """The terminal is connected but its prices stopped moving."""
    w, f = rig.worker["EXNESS"], rig.fake["EXNESS"]
    f.now += timedelta(seconds=300)
    rig.fake["RCG"].now = f.now
    f.tick_lag_s = 45
    rig.plan["XAUUSDm"] = Direction.BUY
    w.tick()
    w.tick()
    refused(rig, "quote_fresh")


def test_no_new_bars_means_no_decision(rig):
    f = rig.fake["EXNESS"]
    f.tick_lag_s = 600                                       # ticks from before the bar closed
    before = dict(rig.worker["EXNESS"]._last_eval)
    f.now += timedelta(seconds=300)
    rig.plan["XAUUSDm"] = Direction.BUY
    rig.worker["EXNESS"]._poll_market()
    rig.worker["EXNESS"]._decide_on_close()
    assert rig.worker["EXNESS"]._last_eval == before and rig.entries() == []


def test_market_gaps_through_the_stop(rig):
    rig.signal()
    f, t = rig.fake["EXNESS"], rig.last(Trade)
    f.bid, f.ask = 2600.0, 2600.3                            # far below the 2640 stop
    f.close(t.broker_position_ticket, 2600.0, reason=4)      # filled at the gap price
    rig.tick()
    t = rig.last(Trade)
    assert t.close_price == D("2600") and t.r_multiple < D("-4")    # the real loss, not -1R
    rig.signal()                                             # the loss counts at once
    assert rig.last(RiskDecision).checks["consecutive_losses"]["streak"] == 1


def test_fill_beyond_the_stop_is_closed_at_once(rig):
    f, send = rig.fake["EXNESS"], rig.fake["EXNESS"].order_send
    f.fill_slippage = -12.0                                  # BUY filled at 2638.40, stop 2640

    def drop_then_send(req):
        if "position" not in req:
            f.bid, f.ask = 2638.1, 2638.4                    # the market fell as we sent it
        return send(req)
    f.order_send = drop_then_send
    rig.signal()
    assert f.open_positions == {} and rig.actions("emergency_close") == 1
    rig.tick()
    assert rig.last(Trade).close_reason == "emergency"


def _news(rig, minutes):
    rig.db.add(NewsEvent(
        provider="test", provider_event_id="x", title="CPI", currency="USD", country="US",
        impact=NewsImpact.HIGH, category="inflation",
        scheduled_at=rig.fake["EXNESS"].now + timedelta(minutes=minutes),
        affected_instruments=["XAUUSD", "US30", "NAS100"]))
    rig.db.commit()


def test_news_blackout_blocks_entries_only(rig):
    rig.signal("RCG", symbol="US30.cash")
    t, f = rig.last(Trade), rig.fake["RCG"]
    _news(rig, 20)
    rig.signal()
    refused(rig, "news_blackout")
    tk = t.broker_position_ticket
    f.open_positions[tk] = f.open_positions[tk]._replace(sl=0.0)
    rig.tick()
    assert f.open_positions[tk].sl == 2640.0                 # open trades stay protected


@pytest.mark.parametrize("side", [Direction.BUY, Direction.SELL])
def test_spread_spike_blocks_both_directions(rig, side):
    """A SELL enters at the bid, so its reward/risk looks fine in a spike: the spread limit has
    to catch it."""
    f = rig.fake["EXNESS"]
    f.ask = f.bid + 0.75                                     # usual 0.20 on the bars, limit 0.60
    rig.signal(side=side)
    refused(rig, "spread")
    f.ask = f.bid + 0.30
    rig.signal(side=side)
    assert rig.last(Trade).status is TradeStatus.OPEN


def test_unclear_broker_answer(rig):
    f = rig.fake["EXNESS"]
    f.silent_fills = True
    rig.signal()
    assert rig.last(Trade).status is TradeStatus.SUBMITTED
    rig.tick()
    t = rig.last(Trade)
    assert t.status is TradeStatus.OPEN and t.stop_verified_at and len(rig.entries()) == 1


def test_broker_refuses_everything(rig):
    rig.fake["EXNESS"].send_retcode = 10018                  # market closed
    for _ in range(3):
        rig.signal()
    assert len(rig.entries()) == 3                           # once per signal, never repeated
    rig.db.rollback()
    held = rig.db.scalar(select(func.count()).select_from(RiskReservation).where(
        RiskReservation.status != ReservationStatus.RELEASED))
    assert held == 0


def test_database_outage(rig, monkeypatch):
    rig.signal()
    w, real = rig.worker["EXNESS"], rig.worker["EXNESS"].Session

    def down():
        raise OperationalError("select 1", {}, Exception("connection refused"))
    w.Session = down
    rig.plan["XAUUSDm"] = Direction.SELL
    for _ in range(2):
        with pytest.raises(OperationalError):                # nothing can be recorded ...
            rig.tick(60, only="EXNESS")
    assert len(rig.entries()) == 1                           # ... so nothing is ordered
    assert len(rig.fake["EXNESS"].open_positions) == 1       # the broker still holds the stop
    w.Session = real
    assert rig.tick(60)["EXNESS"] is ConnectionStatus.CONNECTED
    assert rig.last(Trade).status is TradeStatus.OPEN


def test_both_brokers_share_the_risk(rig):
    """Signals on all six markets on one bar: never more than 4 trades or 2% of both accounts."""
    rig.plan = {s: Direction.BUY for f in rig.fake.values() for s in f.symbols
                if s not in ("EURUSDm", "BTCUSDm")}
    assert len(rig.plan) == 6
    rig.tick(300)
    rig.db.rollback()
    risks = list(rig.db.scalars(select(RiskReservation.risk_amount)))
    sent = len(rig.entries("RCG")) + len(rig.entries("EXNESS"))
    assert 2 <= sent == len(risks) <= 4
    assert sum(risks) <= D("20025") * 2 / 100
    why = " ".join(rig.db.scalars(select(TradingSignal.rejection_reason).where(
        TradingSignal.rejection_reason.is_not(None))))
    assert "open_trades" in why or "portfolio_risk" in why or "correlation" in why


def test_one_broker_down_stops_new_trades_on_the_other(rig):
    rig.fake["EXNESS"].terminal_connected = False
    for _ in range(6):
        rig.tick(60)
    rig.signal("RCG")
    refused(rig, "portfolio_risk", "RCG")
    rig.fake["EXNESS"].terminal_connected = True
    rig.tick(60)
    rig.signal("RCG")
    assert len(rig.entries("RCG")) == 1


def test_restart_with_an_open_trade(rig):
    rig.signal()
    f, t = rig.fake["EXNESS"], rig.last(Trade)
    f.open_positions[t.broker_position_ticket] = \
        f.open_positions[t.broker_position_ticket]._replace(sl=0.0)
    rig.worker["EXNESS"] = tw.make_worker(BrokerCode.EXNESS, f)        # a new process
    rig.tick()
    assert f.open_positions[t.broker_position_ticket].sl == 2640.0
    rig.signal()
    assert len(rig.entries()) == 1 and "already open" in rig.last(TradingSignal).rejection_reason


def test_three_losses_in_a_row_stop_the_day(rig):
    f = rig.fake["EXNESS"]
    for _ in range(3):
        rig.signal()
        f.close(rig.last(Trade).broker_position_ticket, 2640.0)
        rig.tick()
    rig.signal()
    s = rig.last(TradingSignal)
    assert "consecutive_losses" in s.rejection_reason and len(rig.entries()) == 3


def test_weekend(db, monkeypatch):
    """Friday's last quote stays on the screen: no bars, no decisions, the trade is kept."""
    rig = Rig(db, monkeypatch, start=datetime(2026, 12, 11, 19, 2, 30, tzinfo=UTC))
    rig.signal()
    t, f = rig.last(Trade), rig.fake["EXNESS"]
    frozen = f.symbol_info_tick("XAUUSDm")
    monkeypatch.setattr(f, "symbol_info_tick", lambda name: frozen)
    last = dict(rig.worker["EXNESS"]._last_eval)
    rig.plan["XAUUSDm"] = Direction.SELL
    f.now += timedelta(hours=20)                             # Saturday
    rig.fake["RCG"].now = f.now
    w = rig.worker["EXNESS"]
    w._poll_market()
    w._decide_on_close()
    assert w._last_eval == last and len(rig.entries()) == 1
    w._protect(rig.db)
    assert rig.last(Trade).id == t.id and rig.last(Trade).status is TradeStatus.OPEN
    q = SimpleNamespace(age_s=20 * 3600)
    assert not w.risk._quote_fresh(q, 0).passed


def test_accounts_are_demo(rig):
    rig.db.rollback()
    assert {a.mode.value for a in rig.db.scalars(select(TradingAccount))} == {"demo"}
