"""(6) Risk Management Engine.

Every signal goes through these gates, in order. All gates are evaluated and recorded; the
first failing *enforced* gate is the rejection reason.

 1 controls          auto-trading on, no emergency stop, strategy, broker and instrument
                     enabled, account mode matches the controls mode
 2 settings_approved the active risk limits have been approved by the operator
 3 signal_state      signal CONFIRMED, not older than the signal TTL, not already reserved
 3a arbitration      this account has not already traded the same setup, by any strategy
 3b quote_fresh      the broker's last quote is recent
 4 news_blackout     no high-impact event for the instrument/USD inside the blackout window
 5 spread            current spread <= the symbol's (or default) maximum; with none set, <= a
                     multiple of the symbol's recent median (RISK_MAX_SPREAD_MULT)
 6 price_vs_levels   the live entry price is still between the stop and the target
 7 risk_reward       live R:R >= minimum
 8 sizing            volume for 1% of equity (broker calculation, slippage, commission)
 9 open_trades       portfolio open trades < max; this instrument on this account < max
10 consecutive_losses  not locked out after N consecutive losses today (UTC)
11 daily_loss        account and portfolio loss today < max (vs equity at the UTC day start)
12 drawdown          account and portfolio drawdown from peak equity < max
13 portfolio_risk    open + reserved risk across both brokers + this trade <= combined cap
14 correlation       same-direction risk on correlated instruments (US30 + NAS100; one
                     instrument at both brokers) + this trade <= correlated cap
15 margin            required margin <= max share of free margin

Modes: 'shadow' (gates 1-2 reported, not enforced; nothing reserved) until execution exists;
'enforce' (all gates enforced; an approved decision atomically reserves the risk). On
PostgreSQL the reserve path holds a transaction-level advisory lock so the two broker workers
cannot both pass the portfolio gates with the same headroom. The terminal is only called before
the lock is taken: a frozen terminal must not block the other broker's worker.

Combined limits fail closed: no new trade when the accounts use different currencies, when an
active account's balance is unknown or old, or when a retired account still has open risk.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Protocol

from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from app.brokers.interfaces import AccountSnapshot, MarketTick
from app.core.config import Settings
from app.domain import (
    AuditCategory,
    CanonicalInstrument,
    Direction,
    ReservationStatus,
    Severity,
    SignalStatus,
    Timeframe,
    TradeStatus,
)
from app.market_data.servertime import rule_for
from app.models import (
    AccountSnapshot as SnapshotRow,
)
from app.models import (
    AuditEvent,
    Broker,
    BrokerSymbol,
    Candle,
    Instrument,
    RiskDecision,
    RiskReservation,
    RiskSetting,
    StrategyControl,
    StrategySetting,
    Trade,
    TradingAccount,
    TradingControl,
    TradingSignal,
)
from app.news.service import blackout as news_blackout
from app.risk.sizing import SizingRejected, size_position
from app.services.reporting import audit
from app.strategies.registry import why_not_tradable

SIGNAL_TTL = timedelta(minutes=10)
ALGO_OFF = ("Algo Trading is switched off in the MT5 terminal (toolbar button, and Tools > "
            "Options > Expert Advisors > Allow algorithmic trading)")
ADVISORY_LOCK_KEY = 5_150_001
OPEN = (ReservationStatus.RESERVED, ReservationStatus.ACTIVE)

CORRELATION_GROUPS = {
    CanonicalInstrument.US30: "us_indices",
    CanonicalInstrument.NAS100: "us_indices",
    CanonicalInstrument.XAUUSD: "gold",
}
GATE_ORDER = ["controls", "settings_approved", "signal_state", "arbitration", "quote_fresh",
              "news_blackout", "spread", "price_vs_levels", "risk_reward", "sizing",
              "open_trades", "consecutive_losses", "daily_loss", "drawdown",
              "portfolio_risk", "correlation", "margin"]
SHADOW_ADVISORY = {"controls", "settings_approved"}


class BrokerCalc(Protocol):
    """The subset of the broker adapter the risk engine needs (live terminal data)."""

    def account(self) -> AccountSnapshot: ...
    def latest_tick(self, symbol: str, server_offset_min: int,
                    dst_rule: str = "none") -> MarketTick: ...
    def calc_profit(self, symbol: str, direction: Direction, volume: Decimal,
                    price_open: Decimal, price_close: Decimal) -> Decimal: ...
    def calc_margin(self, symbol: str, direction: Direction, volume: Decimal,
                    price: Decimal) -> Decimal: ...


@dataclass
class Gate:
    passed: bool
    reason: str | None = None
    detail: dict | None = None


def _d(x) -> Decimal:
    return x if isinstance(x, Decimal) else Decimal(str(x))


def _pct(part: Decimal, whole: Decimal) -> Decimal:
    return (part / whole * 100).quantize(Decimal("0.0001")) if whole else Decimal(0)


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _json(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, dict):
        return {k: _json(x) for k, x in v.items()}
    if isinstance(v, list | tuple):
        return [_json(x) for x in v]
    return v


def strategy_off(db: Session, strategy_setting_id: int | None) -> str | None:
    """Why this strategy may not trade, or None. Read from the database every time."""
    s = db.get(StrategySetting, strategy_setting_id) if strategy_setting_id else None
    name = s.name if s else ""
    if why := why_not_tradable(name):
        return f"strategy {name or '?'} may not trade: {why}"
    c = db.get(StrategyControl, name, populate_existing=True)
    return None if c is not None and c.trading_enabled else f"strategy {name} is switched off"


def usual_spread_points(db: Session, broker_symbol_id: int, bars: int = 500) -> int | None:
    """Median recorded spread of the newest M5 bars (about two trading days)."""
    v = sorted(x for x in db.scalars(select(Candle.spread_points).where(
        Candle.broker_symbol_id == broker_symbol_id, Candle.timeframe == Timeframe.M5)
        .order_by(Candle.open_time.desc()).limit(bars)) if x)
    return v[len(v) // 2] if len(v) >= 50 else None


# ---- shared state queries (also used by GET /risk/status) -------------------------------
def active_limits(db: Session, account_id: int | None = None) -> RiskSetting | None:
    q = select(RiskSetting).where(RiskSetting.is_active).order_by(RiskSetting.version.desc())
    if account_id is not None:
        row = db.scalar(q.where(RiskSetting.scope == "account",
                                RiskSetting.account_id == account_id))
        if row:
            return row
    return db.scalar(q.where(RiskSetting.scope == "portfolio"))


def account_state(db: Session, account: TradingAccount, now: datetime,
                  live_equity: Decimal | None = None) -> dict:
    """Equity, start-of-day equity, peak equity and open risk for one account."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    latest = db.scalar(select(SnapshotRow).where(SnapshotRow.account_id == account.id)
                       .order_by(SnapshotRow.taken_at.desc()).limit(1))
    equity = live_equity if live_equity is not None else (
        latest.equity if latest else account.last_equity)
    before = db.scalar(select(SnapshotRow).where(SnapshotRow.account_id == account.id,
                                                 SnapshotRow.taken_at < midnight)
                       .order_by(SnapshotRow.taken_at.desc()).limit(1))
    first_today = db.scalar(select(SnapshotRow).where(SnapshotRow.account_id == account.id,
                                                      SnapshotRow.taken_at >= midnight)
                            .order_by(SnapshotRow.taken_at).limit(1))
    # Deposits/withdrawals today are not trading P/L: move the starting point by them.
    cf_now = (latest.cash_flow_today or Decimal(0)) if latest is not None and \
        _utc(latest.taken_at) >= midnight else Decimal(0)
    if before is not None:
        day_start = before.equity + cf_now
    elif first_today is not None:
        day_start = first_today.equity + cf_now - (first_today.cash_flow_today or Decimal(0))
    else:
        day_start = equity
    peak = db.scalar(select(func.max(SnapshotRow.equity))
                     .where(SnapshotRow.account_id == account.id))
    peak = max(_d(peak), _d(equity)) if peak is not None and equity is not None else equity
    open_risk = db.scalar(select(func.coalesce(func.sum(RiskReservation.risk_amount), 0))
                          .where(RiskReservation.account_id == account.id,
                                 RiskReservation.status.in_(OPEN)))
    n_open = db.scalar(select(func.count()).select_from(RiskReservation)
                       .where(RiskReservation.account_id == account.id,
                              RiskReservation.status.in_(OPEN)))
    equity = _d(equity) if equity is not None else None
    return {
        "account_id": account.id, "currency": account.currency, "equity": equity,
        "equity_age_s": (now - _utc(latest.taken_at)).total_seconds() if latest else None,
        "day_start_equity": _d(day_start) if day_start is not None else None,
        "peak_equity": _d(peak) if peak is not None else None,
        "daily_loss_pct": _pct(_d(day_start) - equity, _d(day_start))
        if equity is not None and day_start else Decimal(0),
        "drawdown_pct": _pct(_d(peak) - equity, _d(peak))
        if equity is not None and peak else Decimal(0),
        "open_risk": _d(open_risk), "open_positions": n_open,
    }


def portfolio_state(db: Session, now: datetime, live: dict[int, Decimal] | None = None,
                    max_age_s: float = 300) -> dict:
    """Combined state of the active accounts. `problems` lists what makes the combined figures
    unreliable; new trades are refused while there is any. `live` = equity read just now."""
    live = live or {}
    accounts = db.scalars(select(TradingAccount).where(TradingAccount.is_active)).all()
    states = [account_state(db, a, now, live.get(a.id)) for a in accounts]
    problems = []
    for a, s in zip(accounts, states, strict=True):
        if s["equity"] is None:
            problems.append(f"account {a.login}: balance unknown")
        elif a.id not in live and (s["equity_age_s"] is None or s["equity_age_s"] > max_age_s):
            age = s["equity_age_s"]
            problems.append(f"account {a.login}: last balance is "
                            + (f"{age / 60:.0f} min old" if age is not None else "undated"))
    orphans = db.execute(select(TradingAccount.login, func.count()).join(
        RiskReservation, RiskReservation.account_id == TradingAccount.id).where(
        TradingAccount.is_active.is_(False), RiskReservation.status.in_(OPEN))
        .group_by(TradingAccount.login)).all()
    problems += [f"account {login} is no longer connected but still has {n} open trade(s)"
                 for login, n in orphans]
    states = [s for s in states if s["equity"] is not None]
    currencies = sorted({s["currency"] for s in states})
    out = {"accounts": states, "currencies": currencies, "same_currency": len(currencies) <= 1,
           "problems": problems}
    if states and out["same_currency"]:
        eq = sum(s["equity"] for s in states)
        start = sum(s["day_start_equity"] for s in states)
        peak = sum(s["peak_equity"] for s in states)
        risk = sum(s["open_risk"] for s in states)
        out.update(equity=eq, day_start_equity=start, peak_equity=peak, open_risk=risk,
                   open_risk_pct=_pct(risk, eq), daily_loss_pct=_pct(start - eq, start),
                   drawdown_pct=_pct(peak - eq, peak),
                   open_positions=sum(s["open_positions"] for s in states))
    return out


def consecutive_losses(db: Session, now: datetime, n: int) -> tuple[bool, int]:
    """Locked out if the last n closed trades (all accounts) were losses and the latest of
    them closed today (UTC). The lockout lifts at the next UTC day."""
    rows = db.execute(select(Trade.realized_pnl, Trade.closed_at)
                      .where(Trade.status == TradeStatus.CLOSED, Trade.closed_at.is_not(None))
                      .order_by(Trade.closed_at.desc()).limit(n)).all()
    streak = 0
    for pnl, _ in rows:
        if pnl is not None and pnl < 0:
            streak += 1
        else:
            break
    today = now.date()
    locked = streak >= n and bool(rows) and _utc(rows[0][1]).date() == today
    return locked, streak


# ---- the engine ---------------------------------------------------------------------------
class RiskEngine:
    def __init__(self, settings: Settings):
        self.s = settings

    def evaluate(self, db: Session, signal: TradingSignal, broker: BrokerCalc,
                 mode: str = "shadow", now: datetime | None = None) -> RiskDecision:
        if mode not in ("shadow", "enforce"):
            raise ValueError(mode)
        existing = db.scalar(select(RiskDecision).where(RiskDecision.signal_id == signal.id,
                                                        RiskDecision.mode == mode))
        if existing:
            return existing
        now = now or datetime.now(UTC)
        account = db.get(TradingAccount, signal.account_id)
        bs = db.get(BrokerSymbol, signal.broker_symbol_id)
        instrument = db.get(Instrument, signal.instrument_id)
        broker_row = db.get(Broker, account.broker_id)
        limits = active_limits(db, account.id)
        gates: dict[str, Gate] = {}
        snap = broker.account()           # live equity and free margin from the terminal
        offset = account.server_utc_offset_min
        quote = broker.latest_tick(bs.symbol, offset or 0, rule_for(broker_row))
        point = Decimal(1).scaleb(-(bs.digits if bs.digits is not None else 5))
        buy = signal.direction is Direction.BUY
        entry = _d(quote.ask if buy else quote.bid)
        stop, target = signal.stop_loss, signal.take_profit
        inside = target is not None and ((stop < entry < target) if buy
                                         else (target < entry < stop))
        sizing = None
        if limits is not None:
            sizing, gates["sizing"] = self._size(broker, broker_row, bs, signal, limits, snap,
                                                 entry, point, inside)
            gates["margin"] = self._margin(broker, bs, signal, sizing, entry, snap)

        # No terminal calls from here on: the other broker's worker may be waiting for the lock.
        if mode == "enforce" and db.bind.dialect.name == "postgresql":
            db.execute(text(f"SET LOCAL lock_timeout = {int(self.s.risk_lock_timeout_ms)}"))
            db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": ADVISORY_LOCK_KEY})

        gates["controls"] = self._controls(db, account, bs, snap, signal)
        gates["settings_approved"] = Gate(
            bool(limits and limits.approved),
            None if limits and limits.approved else "risk limits not approved by the operator",
            {"risk_setting_id": limits.id if limits else None,
             "version": limits.version if limits else None})
        if limits is None:
            return self._finish(db, signal, account, mode, gates | {
                "signal_state": Gate(False, "no active risk limits")}, None, snap, now)

        gates["signal_state"] = self._signal_state(db, signal, now)
        gates["arbitration"] = self._arbitration(db, signal)
        gates["quote_fresh"] = self._quote_fresh(quote, offset)
        gates["news_blackout"] = self._news(db, instrument, limits, now)
        spread_pts = int(((quote.ask - quote.bid) / point).to_integral_value())
        max_spread = bs.max_spread_points or limits.max_spread_points
        note = None if max_spread else "no spread limit configured"
        if not max_spread and self.s.risk_max_spread_mult and (
                usual := usual_spread_points(db, bs.id)):
            max_spread = int(usual * self.s.risk_max_spread_mult)
            note = f"{self.s.risk_max_spread_mult:g} x the usual {usual} points"
        gates["spread"] = Gate(max_spread is None or spread_pts <= max_spread,
                               f"spread {spread_pts} > {max_spread} points"
                               if max_spread is not None and spread_pts > max_spread else None,
                               {"spread_points": spread_pts, "max_points": max_spread,
                                "note": note})
        gates["price_vs_levels"] = Gate(inside, None if inside else
                                        f"live price {entry} is outside stop {stop} / "
                                        f"target {target}", {"live_entry": entry})
        rr = abs(target - entry) / abs(entry - stop) if inside else Decimal(0)
        gates["risk_reward"] = Gate(rr >= limits.min_risk_reward,
                                    None if rr >= limits.min_risk_reward else
                                    f"live R:R {rr:.2f} < {limits.min_risk_reward}",
                                    {"live_rr": rr.quantize(Decimal("0.01")),
                                     "signal_rr": signal.risk_reward})

        new_risk = sizing.risk_amount if sizing else Decimal(0)
        portfolio = portfolio_state(db, now, {account.id: snap.equity},
                                    self.s.risk_max_snapshot_age_s)
        gates["open_trades"] = self._open_trades(db, account, instrument, limits, portfolio)
        locked, streak = consecutive_losses(db, now, limits.max_consecutive_losses)
        gates["consecutive_losses"] = Gate(not locked, f"{streak} consecutive losses today"
                                           if locked else None, {"streak": streak})
        gates["daily_loss"] = self._threshold(portfolio, account.id, "daily_loss_pct",
                                              limits.max_daily_loss_pct, "daily loss")
        gates["drawdown"] = self._threshold(portfolio, account.id, "drawdown_pct",
                                            limits.max_drawdown_pct, "drawdown")
        gates["portfolio_risk"] = self._portfolio_risk(portfolio, new_risk, limits)
        gates["correlation"] = self._correlation(db, signal, instrument, portfolio, new_risk)
        return self._finish(db, signal, account, mode, gates, sizing, snap, now, limits)

    # ---- gates ----------------------------------------------------------------------------
    @staticmethod
    def _size(broker, broker_row, bs, signal, limits, snap, entry, point, inside):
        slip_pts = bs.max_slippage_points or limits.max_slippage_points or 0
        try:
            if not inside:
                raise SizingRejected("no valid levels to size against")
            sizing = size_position(
                direction=signal.direction, entry=entry, stop=signal.stop_loss,
                equity=snap.equity, risk_pct=limits.risk_per_trade_pct,
                volume_min=bs.volume_min, volume_step=bs.volume_step, volume_max=bs.volume_max,
                slippage_price=slip_pts * point,
                commission_per_lot=_d((broker_row.adapter_config or {}).get(
                    "commission_per_lot", 0)),
                calc_profit=lambda v, o, c: broker.calc_profit(bs.symbol, signal.direction,
                                                               v, o, c))
        except (SizingRejected, TypeError) as exc:
            return None, Gate(False, f"sizing: {exc}")
        return sizing, Gate(True, None, {
            "volume": sizing.volume, "risk_amount": sizing.risk_amount,
            "risk_pct": sizing.risk_pct, "budget": sizing.budget.quantize(Decimal("0.01")),
            "loss_per_lot": sizing.loss_per_lot, "slippage_points": slip_pts,
            "equity": snap.equity})

    @staticmethod
    def _arbitration(db, signal) -> Gate:
        """One trade per setup and account. The first strategy to reserve the risk wins; this
        runs under the same lock, so two candidates cannot both win."""
        if not signal.opportunity_key:
            return Gate(True, None, {"note": "signal has no setup identity"})
        row = db.execute(
            select(Trade.id, Trade.signal_id, StrategySetting.name, StrategySetting.version)
            .outerjoin(StrategySetting, StrategySetting.id == Trade.strategy_setting_id)
            .where(Trade.account_id == signal.account_id,
                   Trade.opportunity_key == signal.opportunity_key,
                   Trade.status != TradeStatus.REJECTED)).first()
        detail = {"opportunity": signal.opportunity_key}
        if row is None:
            return Gate(True, None, detail)
        return Gate(False, f"setup already used by trade {row.id} ({row.name} v{row.version}, "
                           f"signal {row.signal_id})",
                    {**detail, "winner_trade_id": row.id, "winner_signal_id": row.signal_id,
                     "winner_strategy": row.name})

    def _quote_fresh(self, quote, offset) -> Gate:
        if offset is None:
            return Gate(False, "broker server time is not known yet; quote age unknown")
        limit, age = self.s.risk_max_quote_age_s, round(quote.age_s, 1)
        ok = abs(age) <= limit                   # far in the future = a wrong clock or offset
        return Gate(ok, None if ok else f"last quote is {age} s old, max {limit} s",
                    {"age_s": age, "max_s": limit})

    @staticmethod
    def _controls(db, account, bs, snap, signal) -> Gate:
        # Read again from the database: an emergency stop may have been pressed just now.
        ctl = db.get(TradingControl, 1, populate_existing=True)
        problems = []
        if ctl is None or not ctl.auto_trading_enabled:
            problems.append("automated trading is off")
        if ctl is not None and ctl.emergency_stop_active:
            problems.append("emergency stop active")
        if why := strategy_off(db, signal.strategy_setting_id):
            problems.append(why)
        if not account.trading_enabled:
            problems.append("trading disabled for this broker account")
        if not bs.trading_enabled:
            problems.append("trading disabled for this instrument")
        if ctl is not None and account.mode != ctl.mode:
            problems.append(f"account is {account.mode.value}, controls are {ctl.mode.value}")
        if not snap.trade_allowed:
            problems.append(ALGO_OFF)
        return Gate(not problems, "; ".join(problems) or None)

    @staticmethod
    def _signal_state(db, signal, now) -> Gate:
        if signal.status is not SignalStatus.CONFIRMED:
            return Gate(False, f"signal is {signal.status.value}")
        age = now - _utc(signal.trigger_bar_time) - timedelta(minutes=5)
        if age > SIGNAL_TTL:
            return Gate(False, f"signal is {age.total_seconds() / 60:.0f} min old")
        taken = db.scalar(select(RiskReservation.id).where(RiskReservation.signal_id == signal.id))
        if taken:
            return Gate(False, "signal already has a reservation")
        return Gate(True, None, {"age_s": age.total_seconds()})

    def _news(self, db, instrument, limits, now) -> Gate:
        if self.s.news_provider:
            last = db.scalar(select(func.max(AuditEvent.occurred_at)).where(
                AuditEvent.action.in_(("calendar_refreshed", "calendar_imported"))))
            age_h = (now - _utc(last)).total_seconds() / 3600 if last else None
            if age_h is None or age_h > self.s.news_max_age_hours:
                return Gate(False, "economic calendar is stale (last refresh "
                            + (f"{age_h:.1f} h ago" if age_h is not None else "never")
                            + f", max {self.s.news_max_age_hours} h); no entries without news",
                            {"provider": self.s.news_provider})
        b = news_blackout(db, instrument.code.value, now, limits.news_blackout_before_min,
                          limits.news_blackout_after_min)
        if b.blocked:
            return Gate(False, b.reason, {"event_id": b.event_id,
                                          "window_min": list(b.window_min)})
        return Gate(True, None, {"provider": self.s.news_provider,
                                 "note": None if self.s.news_provider else
                                 "no news provider configured: imported events only"})

    @staticmethod
    def _open_trades(db, account, instrument, limits, portfolio) -> Gate:
        total = sum(s["open_positions"] for s in portfolio["accounts"])
        same = db.scalar(select(func.count()).select_from(RiskReservation).join(
            TradingSignal, TradingSignal.id == RiskReservation.signal_id).where(
            RiskReservation.account_id == account.id, RiskReservation.status.in_(OPEN),
            TradingSignal.instrument_id == instrument.id))
        reason = None
        if total >= limits.max_open_trades:
            reason = f"{total} open/reserved trades, max {limits.max_open_trades}"
        elif same >= limits.max_trades_per_instrument:
            reason = (f"{same} open/reserved {instrument.code.value} on this account, "
                      f"max {limits.max_trades_per_instrument}")
        return Gate(reason is None, reason, {"portfolio_open": total, "instrument_open": same})

    @staticmethod
    def _threshold(portfolio, account_id, key, limit, label) -> Gate:
        acc = next(s for s in portfolio["accounts"] if s["account_id"] == account_id)
        vals = {"account": acc[key], "portfolio": portfolio.get(key), "limit": limit}
        for scope in ("account", "portfolio"):
            v = vals[scope]
            if v is not None and v >= limit:
                return Gate(False, f"{scope} {label} {v:.2f}% >= {limit}%", vals)
        return Gate(True, None, vals)

    def _portfolio_risk(self, portfolio, new_risk, limits) -> Gate:
        if not portfolio["same_currency"]:
            return Gate(False, "accounts use different currencies "
                               f"{portfolio['currencies']}; portfolio limits cannot be checked")
        if portfolio["problems"]:
            return Gate(False, "combined risk cannot be checked: "
                        + "; ".join(portfolio["problems"]), {"problems": portfolio["problems"]})
        total = portfolio["open_risk"] + new_risk
        pct = _pct(total, portfolio["equity"])
        cap = limits.max_combined_open_risk_pct or Decimal(self.s.max_combined_open_risk_pct)
        return Gate(pct <= cap, None if pct <= cap else
                    f"portfolio open risk would be {pct:.2f}% > {cap}%",
                    {"open_risk": portfolio["open_risk"], "new_risk": new_risk,
                     "pct_after": pct, "cap": cap})

    def _correlation(self, db, signal, instrument, portfolio, new_risk) -> Gate:
        group = CORRELATION_GROUPS.get(instrument.code)
        members = [c for c, g in CORRELATION_GROUPS.items() if g == group]
        existing = db.scalar(select(func.coalesce(func.sum(RiskReservation.risk_amount), 0))
                             .join(TradingSignal, TradingSignal.id == RiskReservation.signal_id)
                             .join(Instrument, Instrument.id == TradingSignal.instrument_id)
                             .where(RiskReservation.status.in_(OPEN),
                                    TradingSignal.direction == signal.direction,
                                    Instrument.code.in_(members)))
        eq = portfolio.get("equity")
        if not eq:
            return Gate(False, "portfolio equity unknown")
        pct = _pct(_d(existing) + new_risk, eq)
        cap = Decimal(str(self.s.max_correlated_risk_pct))
        return Gate(pct <= cap, None if pct <= cap else
                    f"{group} {signal.direction.value} risk would be {pct:.2f}% > {cap}%",
                    {"group": group, "existing": _d(existing), "pct_after": pct, "cap": cap})

    def _margin(self, broker, bs, signal, sizing, entry, snap) -> Gate:
        if sizing is None:
            return Gate(False, "no size to check margin for")
        need = broker.calc_margin(bs.symbol, signal.direction, sizing.volume, entry)
        allowed = snap.margin_free * Decimal(str(self.s.max_margin_usage_pct)) / 100
        return Gate(need <= allowed, None if need <= allowed else
                    f"margin {need:.2f} > {self.s.max_margin_usage_pct}% of free margin",
                    {"required": need, "allowed": allowed.quantize(Decimal("0.01")),
                     "free_margin": snap.margin_free})

    # ---- outcome --------------------------------------------------------------------------
    def _finish(self, db, signal, account, mode, gates, sizing, snap, now,
                limits=None) -> RiskDecision:
        enforced = [g for g in GATE_ORDER if g in gates
                    and not (mode == "shadow" and g in SHADOW_ADVISORY)]
        failed = next((g for g in enforced if not gates[g].passed), None)
        approved = failed is None
        reservation = None
        if approved and mode == "enforce":
            reservation = RiskReservation(
                account_id=account.id, signal_id=signal.id, risk_setting_id=limits.id,
                risk_amount=sizing.risk_amount, risk_pct_of_equity=sizing.risk_pct,
                equity_at_reservation=snap.equity, status=ReservationStatus.RESERVED)
            db.add(reservation)
            db.flush()
        checks = {name: {"passed": g.passed, "reason": g.reason,
                         "enforced": not (mode == "shadow" and name in SHADOW_ADVISORY),
                         **_json(g.detail or {})} for name, g in gates.items()}
        row = RiskDecision(
            signal_id=signal.id, account_id=account.id, mode=mode, approved=approved,
            rejected_by=failed, reason=(gates[failed].reason or "")[:300] if failed else None,
            volume=sizing.volume if sizing else None,
            risk_amount=sizing.risk_amount if sizing else None,
            risk_pct_of_equity=sizing.risk_pct if sizing else None,
            margin_required=_d(checks["margin"]["required"]) if "margin" in checks
            and "required" in checks["margin"] else None,
            equity=snap.equity, reservation_id=reservation.id if reservation else None,
            checks=checks)
        db.add(row)
        db.flush()
        audit(db, AuditCategory.RISK, f"risk:{mode}",
              "risk_approved" if approved else "risk_rejected",
              f"{signal.direction.value} signal {signal.id}: "
              + (f"approved {row.volume} lots, risk {row.risk_amount} "
                 f"({row.risk_pct_of_equity}%)" if approved else
                 f"rejected by {failed}: {row.reason}"),
              Severity.INFO if approved else Severity.WARNING,
              account_id=account.id, signal_id=signal.id, mode=mode)
        return row


# ---- reservation lifecycle (used by execution in Phase 6) --------------------------------
def activate(db: Session, reservation_id: int, trade_id: int) -> None:
    db.execute(update(RiskReservation).where(RiskReservation.id == reservation_id).values(
        status=ReservationStatus.ACTIVE, trade_id=trade_id, released_at=None,
        release_reason=None))


def release(db: Session, reservation_id: int, reason: str, now: datetime | None = None) -> None:
    db.execute(update(RiskReservation).where(
        RiskReservation.id == reservation_id,
        RiskReservation.status.in_(OPEN)).values(
        status=ReservationStatus.RELEASED, released_at=now or datetime.now(UTC),
        release_reason=reason[:100]))


def release_stale(db: Session, now: datetime, timeout: timedelta) -> int:
    """RESERVED with no trade after `timeout` -> RELEASED (the order never happened)."""
    res = db.execute(update(RiskReservation).where(
        RiskReservation.status == ReservationStatus.RESERVED,
        RiskReservation.trade_id.is_(None),
        RiskReservation.created_at < now - timeout).values(
        status=ReservationStatus.RELEASED, released_at=now,
        release_reason="no trade within reservation timeout"))
    return res.rowcount or 0
