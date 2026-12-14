import dataclasses
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import func, select

from app.domain import BrokerCode, Direction, SignalStatus, Timeframe
from app.models import AuditEvent, BrokerSymbol, TradingAccount
from app.strategies import service as signals
from app.strategies.interfaces import NoTrade, SignalCandidate
from tests.test_worker import exness, make_worker


def count(db, model, *where):
    return db.scalar(select(func.count()).select_from(model).where(*where))


def setup_world(db):
    fake = exness()
    make_worker(BrokerCode.EXNESS, fake).tick()
    acc = db.scalar(select(TradingAccount))
    bs = db.scalar(select(BrokerSymbol).where(BrokerSymbol.symbol == "XAUUSDm"))
    return fake, acc, bs


def candidate(ev, *, uid="mtf_price_action:v1:XAUUSDm:BUY:20261209T1300", rejection=None):
    t = ev.view.by_timeframe[Timeframe.M5].as_of.to_pydatetime()
    return SignalCandidate(
        signal_uid=uid, direction=Direction.BUY, setup_type="bos_retest", setup_time=t,
        trigger_timeframe=Timeframe.M5, trigger_bar_time=t, entry_price=Decimal("2650.20"),
        stop_loss=Decimal("2640.00"), take_profit=None if rejection else Decimal("2680.80"),
        risk_reward=None if rejection else Decimal("3.0"), m15_setup_confirmed=True,
        m5_entry_confirmed=True, score=Decimal(3), rejection_reason=rejection,
        decision_inputs={"setup": {"type": "bos_retest"}})


def test_worker_runs_strategy_without_errors(db):
    setup_world(db)
    assert count(db, AuditEvent, AuditEvent.action == "strategy_failed") == 0
    assert count(db, AuditEvent, AuditEvent.action == "decision") == 3   # one per symbol


def test_live_evaluation_explains_itself(db):
    fake, acc, bs = setup_world(db)
    ev = signals.evaluate(db, bs, acc, fake.now)
    assert isinstance(ev.decision, (NoTrade, SignalCandidate))
    if isinstance(ev.decision, NoTrade):
        assert ev.decision.reason and ev.decision.stage in {"data", "htf", "setup", "trigger"}


def test_record_confirmed_signal_with_audit_trail(db):
    fake, acc, bs = setup_world(db)
    ev = signals.evaluate(db, bs, acc, fake.now)
    ev = dataclasses.replace(ev, decision=candidate(ev))
    sig = signals.record(db, bs, acc, ev)
    db.commit()
    assert sig.status is SignalStatus.CONFIRMED
    assert sig.signal_uid.startswith(f"a{acc.id}:")
    assert len(sig.analyses) == len(Timeframe)          # linked to the exact analyses used
    assert {a.timeframe for a in sig.analyses} == set(Timeframe)
    assert signals.record(db, bs, acc, ev) is None      # same setup: stored once
    assert count(db, AuditEvent, AuditEvent.action == "signal_confirmed") == 1


def test_newer_signal_supersedes_and_old_ones_expire(db):
    fake, acc, bs = setup_world(db)
    ev = signals.evaluate(db, bs, acc, fake.now)
    first = signals.record(db, bs, acc, dataclasses.replace(ev, decision=candidate(ev)))
    second = signals.record(db, bs, acc, dataclasses.replace(
        ev, decision=candidate(ev, uid="mtf_price_action:v1:XAUUSDm:BUY:20261209T1330")))
    db.commit()
    db.refresh(first)
    assert first.status is SignalStatus.EXPIRED and second.status is SignalStatus.CONFIRMED
    assert signals.expire_stale(db, fake.now + timedelta(minutes=30)) == 1
    db.commit()
    db.refresh(second)
    assert second.status is SignalStatus.EXPIRED


def test_rejected_candidate_is_stored_as_rejected(db):
    fake, acc, bs = setup_world(db)
    ev = signals.evaluate(db, bs, acc, fake.now)
    rej = candidate(ev, uid="x:rej:1", rejection="target_blocked: test")
    sig = signals.record(db, bs, acc, dataclasses.replace(ev, decision=rej))
    assert sig.status is SignalStatus.REJECTED and sig.take_profit is None
    assert sig.rejection_reason == "target_blocked: test"


def test_signal_api(db, client):
    fake, acc, bs = setup_world(db)
    ev = signals.evaluate(db, bs, acc, fake.now)
    sig = signals.record(db, bs, acc, dataclasses.replace(ev, decision=candidate(ev)))
    db.commit()

    rows = client.get("/signals", params={"account_id": acc.id, "status": "confirmed"}).json()
    assert [r["id"] for r in rows] == [sig.id]
    assert rows[0]["symbol"] == "XAUUSDm" and rows[0]["direction"] == "BUY"
    detail = client.get(f"/signals/{sig.id}").json()
    assert len(detail["analysis_ids"]) == 5 and detail["decision_inputs"]["setup"]
    assert client.get("/signals/9999").status_code == 404
    assert client.get("/signals", params={"status": "rejected"}).json() == []

    live = client.get(f"/strategy/{acc.id}/XAUUSD/evaluate").json()
    assert live["symbol"] == "XAUUSDm" and live["outcome"]
