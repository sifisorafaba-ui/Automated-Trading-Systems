"""One worker process per broker terminal.

    python -m app.brokers.worker --broker RCG
    python -m app.brokers.worker --broker EXNESS

Two cadences (redesign Phase 1):

* Slow cycle, every WORKER_HEARTBEAT_S: (re)connect -> safety checks -> heartbeat
  (balance/equity snapshot) -> trade protection -> symbol discovery (hourly) -> full
  completed-bar catch-up, analysis and strategy every WORKER_HISTORY_REFRESH_S.
* Fast poll, every MARKET_POLL_S (MARKET_FAST_SYNC=true): latest tick per symbol and newly
  completed bars stored as soon as a tick shows they closed (app/brokers/market_monitor.py).
  With STRATEGY_ON_BAR_CLOSE=true the strategy then runs on each new M5 bar, once every
  timeframe due at that moment has arrived. The 300 s cycle remains the fallback.
  A failure here is logged and never skips the slow cycle or trade protection.

Any broker failure marks the account DISCONNECTED and the worker retries with backoff; it
never touches the other broker's terminal.

Safety checks on connect (status BLOCKED, nothing synced, retried slowly):
* real-money account while ALLOW_LIVE_ACCOUNT_CONNECTION is false;
* terminal belongs to a different broker than this worker (e.g. paths swapped in .env).
"""

import argparse
import json
import logging
import math
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.analysis.cache import AnalysisCache
from app.analysis.service import ANALYSIS_BARS, analyze_if_stale, engine_from_db
from app.brokers.interfaces import AccountSnapshot, BrokerAdapter, BrokerError
from app.brokers.liveness import Liveness, liveness_path
from app.brokers.market_monitor import MarketMonitor
from app.brokers.mt5_adapter import TerminalNotRunning
from app.brokers.symbols import SYMBOL_TRADE_MODE_DISABLED, discover
from app.core.config import Settings
from app.domain import (
    AccountMode,
    AuditCategory,
    BrokerCode,
    ConnectionStatus,
    MappingSource,
    Severity,
    SignalStatus,
    Timeframe,
)
from app.execution.engine import ExecutionEngine
from app.execution.monitor import TradeMonitor
from app.market_data.servertime import offset_at, rule_for, server_to_utc, standard_offset
from app.market_data.service import TF_SECONDS, bar_missing, bar_problem
from app.models import (
    AccountSnapshot as AccountSnapshotRow,
)
from app.models import (
    Broker,
    BrokerSymbol,
    Candle,
    Instrument,
    LiveStatus,
    TradingAccount,
    TradingControl,
)
from app.risk.engine import ALGO_OFF, RiskEngine, release_stale
from app.services.reporting import audit
from app.strategies import service as signals
from app.strategies.interfaces import NoTrade

log = logging.getLogger(__name__)

# Bars fetched on first sync (and the cap for catch-up after a long outage).
INITIAL_BARS = {Timeframe.D1: 1000, Timeframe.H4: 2000, Timeframe.H1: 3000,
                Timeframe.M15: 5000, Timeframe.M5: 10000}
SYMBOL_REFRESH = timedelta(hours=1)
# A terminal that has just opened or reconnected first shows its saved copy of the newest bars,
# cut off where it stopped. Stored bars are compared with the terminal's again: this many per
# timeframe on the first catch-up after connecting, the newest few on every later one, and a
# catch-up runs on every slow cycle for WORKER_SETTLE_S, with no decisions until it is over.
RECHECK_BARS = 600
# How long a decision waits for the other timeframes closing with an M5 bar. Same as the
# strategy's freshness grace: after it, a missing bar makes the strategy answer stale_data.
BARS_WAIT = timedelta(minutes=2)
BACKOFF_S = (5, 15, 30, 60)
BLOCKED_RETRY_S = 300
# Lower-case words that must appear in the terminal's company name. Override per broker in
# brokers.adapter_config["company_keywords"]; an empty list disables the check.
DEFAULT_COMPANY_KEYWORDS = {BrokerCode.RCG: ["rcg"], BrokerCode.EXNESS: ["exness"]}


class WorkerBlocked(Exception):
    pass


class BrokerWorker:
    def __init__(self, broker_code: BrokerCode, adapter: BrokerAdapter,
                 session_factory: sessionmaker, settings: Settings,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC),
                 beat: Callable[[], None] = lambda: None):
        self.broker_code = BrokerCode(broker_code)
        self.adapter = adapter
        self.Session = session_factory
        self.settings = settings
        self.now = now
        self.beat = beat                                 # "still alive", see liveness.py
        self.terminal_path = settings.terminal_path(self.broker_code.value)
        self.connected = False
        self.blocked = False
        self.account_id: int | None = None
        self._status: ConnectionStatus | None = None
        self._last_symbol_refresh: datetime | None = None
        self._last_history_sync: datetime | None = None
        self._offset_warned = False
        self._last_eval: dict[int, datetime] = {}       # broker_symbol_id -> M5 bar evaluated
        self._last_decision: dict[int, str] = {}        # broker_symbol_id -> last outcome
        self._decisions: dict[int, dict] = {}           # ... and in full, for the dashboard
        self._started_at = now()
        self._publish_failed = False
        self._failed_eval: dict[int, datetime] = {}     # M5 bar whose evaluation raised
        self._on_close = settings.market_fast_sync and settings.strategy_on_bar_close
        self._close_error_logged = False
        self._trade_allowed: bool | None = None          # terminal Algo Trading state
        self._cash_flow: tuple | None = None             # (day, fetched_at, amount)
        self.risk = RiskEngine(settings)
        self.execution = ExecutionEngine(settings, self.risk)
        self.monitor = TradeMonitor(settings)
        self.analysis = AnalysisCache(ANALYSIS_BARS) if settings.analysis_cache else None
        self.failures = 0
        self._last_slow: datetime | None = None
        self._connected_at: datetime | None = None
        self._deep_check = True                          # first catch-up after connecting
        self._last_metrics_log: datetime | None = None
        self._poll_error_logged = False
        self.market = MarketMonitor(adapter, _insert_bars, INITIAL_BARS,
                                    settings.market_max_tick_age_s, self._audit_rejected)

    # ---- one cycle --------------------------------------------------------------------
    def tick(self) -> ConnectionStatus:
        try:
            if not self.connected:
                self._connect()
            now, slow = self.now(), False
            if (not self.settings.market_fast_sync or self._last_slow is None
                    or now - self._last_slow
                    >= timedelta(seconds=self.settings.worker_heartbeat_s)):
                self._slow_cycle()
                self._last_slow, slow = now, True
            if self.settings.market_fast_sync:
                self._poll_market()
            if self._on_close:
                self._decide_on_close()
            if slow:
                self._publish()
            self.failures = 0
            return ConnectionStatus.CONNECTED
        except WorkerBlocked as exc:
            self._drop_connection()
            self.blocked = True
            self._set_status(ConnectionStatus.BLOCKED, str(exc))
            return ConnectionStatus.BLOCKED
        except Exception as exc:  # BrokerError, DB errors, unexpected terminal states
            if isinstance(exc, TerminalNotRunning):
                # Expected while the operator has the terminal closed: no traceback, and
                # nothing to shut down (we never initialised it).
                if self._status is not ConnectionStatus.DISCONNECTED:
                    log.warning("%s: %s", self.broker_code, exc)
            else:
                log.exception("%s worker cycle failed", self.broker_code)
            self._drop_connection()
            self._last_slow = None           # after reconnecting, start with a slow cycle
            self.failures += 1
            self._set_status(ConnectionStatus.DISCONNECTED, f"{type(exc).__name__}: {exc}")
            return ConnectionStatus.DISCONNECTED

    def _slow_cycle(self) -> None:
        """Heartbeat, trade protection, symbols, periodic catch-up. Unchanged from before the
        redesign except that it now also hands the symbol list to the market monitor."""
        snap = self.adapter.account()
        with self.Session() as db:
            self._heartbeat(db, snap)
            db.commit()
            self._protect(db)          # positions first: before data, analysis, signals
            now = self.now()
            # spec_updated_at is cleared when the operator changes a mapping via the API.
            pending = db.scalar(select(func.count()).select_from(BrokerSymbol).where(
                BrokerSymbol.account_id == self.account_id,
                BrokerSymbol.spec_updated_at.is_(None)))
            if (pending or self._last_symbol_refresh is None
                    or now - self._last_symbol_refresh >= SYMBOL_REFRESH):
                self._refresh_symbols(db)
                self._last_symbol_refresh = now
                self._last_history_sync = None  # new/changed symbols: sync now
            if (self._last_history_sync is None or now - self._last_history_sync
                    >= timedelta(seconds=self.settings.worker_history_refresh_s)):
                self._sync_history(db)
                # While settling it stays due, so the first cycle afterwards runs it in full.
                self._last_history_sync = None if self._settling() else now
            db.commit()
            self.market.configure([(m.id, m.symbol) for m in db.scalars(select(BrokerSymbol)
                                   .where(BrokerSymbol.account_id == self.account_id,
                                          BrokerSymbol.trade_mode
                                          != SYMBOL_TRADE_MODE_DISABLED))])

    def _poll_market(self) -> None:
        """Fast path: ticks and newly completed bars. Errors are contained here; a lost
        terminal connection is re-raised so the worker reconnects."""
        try:
            with self.Session() as db:
                account = db.get(TradingAccount, self.account_id)
                if account is None or account.server_utc_offset_min is None:
                    return
                now = self.now()
                self.market.poll(db, account.server_utc_offset_min, rule_for(account.broker),
                                 now)
                db.commit()
            self._poll_error_logged = False
            if (self._last_metrics_log is None or now - self._last_metrics_log
                    >= timedelta(seconds=self.settings.market_metrics_log_s)):
                self._last_metrics_log = now
                log.info("%s %s", self.broker_code, self.market.report(now))
                if self.analysis is not None:
                    log.info("%s %s", self.broker_code, self.analysis.report())
        except BrokerError:
            if not self.adapter.is_connected():
                raise
            self._log_poll_error()
        except Exception:
            self._log_poll_error()

    def _settling(self) -> bool:
        return (self._connected_at is not None and self.now() - self._connected_at
                < timedelta(seconds=self.settings.worker_settle_s))

    def _decide_on_close(self) -> None:
        """Run the strategy for symbols whose newest M5 bar has not been evaluated. An
        evaluation that raised is left to the 300 s cycle, so a bug can't repeat every second.
        Errors are contained: the next cycle still starts with trade protection."""
        if self._settling():
            return
        due = [i for i, t in self.market.last_m5().items()
               if t not in (self._last_eval.get(i), self._failed_eval.get(i))]
        if not due:
            return
        try:
            with self.Session() as db:
                account = db.get(TradingAccount, self.account_id)
                mappings = list(db.scalars(select(BrokerSymbol).where(BrokerSymbol.id.in_(due))
                                           .order_by(BrokerSymbol.id)))
                self._run_analysis(db, account, mappings)
                self._run_strategy(db, account, mappings)
                db.commit()
            self._close_error_logged = False
            self._publish()
        except Exception:
            if not self._close_error_logged:
                log.exception("%s evaluation on bar close failed (300 s cycle still runs)",
                              self.broker_code)
                self._close_error_logged = True

    def _publish(self) -> None:
        """Save what this worker sees now, for the dashboard. In its own session, and never
        allowed to disturb trading or protection."""
        try:
            now, rows = self.now(), {}
            for st in self.market.symbols.values():
                t = st.tick
                rows[f"symbol:{st.broker_symbol_id}"] = {
                    "tick": None if t is None else {"bid": float(t.bid), "ask": float(t.ask),
                                                    "time": t.time_utc.isoformat()},
                    "decision": self._decisions.get(st.broker_symbol_id)}
            rows[f"account:{self.account_id}"] = {
                "since": self._started_at.isoformat(), "metrics": self.market.metrics.summary(),
                "settling": self._settling()}
            with self.Session() as db:
                for key, data in rows.items():
                    db.merge(LiveStatus(key=key, updated_at=now, data=data))
                db.commit()
            self._publish_failed = False
        except Exception:
            if not self._publish_failed:
                log.exception("%s could not save its live status (dashboard only)",
                              self.broker_code)
                self._publish_failed = True

    def _timely(self, m5_open: datetime, lag: float) -> bool:
        """False for a bar that closed before this worker could decide: before it connected or
        during the settling time. Its delay is the start-up, not the speed of the system."""
        if lag >= TF_SECONDS[Timeframe.M5]:
            return False
        if self._connected_at is None:
            return True
        ready = self._connected_at + timedelta(seconds=self.settings.worker_settle_s)
        return m5_open + timedelta(seconds=TF_SECONDS[Timeframe.M5]) >= ready

    def _remember(self, bs_id: int, decision, outcome: str, bar: datetime,
                  lag: float | None) -> None:
        if isinstance(decision, NoTrade):
            stage, details = decision.stage, decision.details
        else:
            stage, details = "signal", {
                "direction": decision.direction.value, "setup": {"type": decision.setup_type},
                "rejection": decision.rejection_reason}
        keep = ("htf", "direction", "setup", "stale", "m5_close_beyond_ema20", "rejection")
        self._decisions[bs_id] = json.loads(json.dumps({
            "outcome": outcome, "stage": stage, "bar": bar.isoformat(),
            "at": self.now().isoformat(), "after_close_s": None if lag is None else round(lag, 1),
            "details": {k: details[k] for k in keep if k in details}}, default=str))

    def _bars_ready(self, db: Session, account: TradingAccount, bs_id: int,
                    last_m5: datetime) -> bool:
        """True when the M5 bar is complete and no timeframe is missing a bar that closed with
        or before it. After BARS_WAIT it is True regardless: the strategy then refuses to trade
        on the missing bar (stale_data) and says so."""
        now = self.now()
        closed = last_m5 + timedelta(seconds=TF_SECONDS[Timeframe.M5])
        st = self.market.symbols.get(bs_id)
        if st is not None and st.tick is not None:
            now = max(now, st.tick.time_utc)         # this PC's clock may run slightly behind
        if now < closed:
            return False
        if now > closed + BARS_WAIT:
            return True
        rule = rule_for(account.broker)
        for tf in Timeframe:
            last = db.scalar(select(func.max(Candle.open_time)).where(
                Candle.broker_symbol_id == bs_id, Candle.timeframe == tf))
            if bar_missing(last, tf, now, account.server_utc_offset_min or 0, rule):
                return False
        return True

    def _log_poll_error(self) -> None:
        if not self._poll_error_logged:         # once per failure streak, not every second
            log.exception("%s market poll failed (slow cycle and protection unaffected)",
                          self.broker_code)
            self._poll_error_logged = True

    def _audit_rejected(self, db: Session, symbol: str, tf: Timeframe,
                        rejected: list[str]) -> None:
        audit(db, AuditCategory.BROKER, self._source, "bars_rejected",
              f"{symbol} {tf.value}: {len(rejected)} bar(s) rejected, e.g. {rejected[0]}",
              Severity.WARNING, account_id=self.account_id, examples=rejected[:5])

    def next_delay_s(self, status: ConnectionStatus) -> float:
        if status is ConnectionStatus.CONNECTED:
            return (self.settings.market_poll_s if self.settings.market_fast_sync
                    else self.settings.worker_heartbeat_s)
        if status is ConnectionStatus.BLOCKED:
            return BLOCKED_RETRY_S
        return BACKOFF_S[min(self.failures, len(BACKOFF_S)) - 1]

    def run_forever(self, stop: threading.Event) -> None:
        log.info("%s worker starting (terminal %s)", self.broker_code, self.terminal_path)
        try:
            while not stop.is_set():
                self.beat()
                left = self.next_delay_s(self.tick())
                while left > 0 and not stop.is_set():    # long waits must not look like a hang
                    self.beat()
                    stop.wait(min(left, 5.0))
                    left -= 5.0
        finally:
            self._drop_connection()
            log.info("%s worker stopped", self.broker_code)

    # ---- steps ------------------------------------------------------------------------
    def _connect(self) -> None:
        snap = self.adapter.connect()
        with self.Session() as db:
            broker = db.scalar(select(Broker).where(Broker.code == self.broker_code))
            if broker is None:
                raise BrokerError(f"broker {self.broker_code} missing; run python -m app.db.seed")
            account = self._upsert_account(db, broker, snap)
            self.account_id = account.id
            db.commit()

            keywords = (broker.adapter_config or {}).get(
                "company_keywords", DEFAULT_COMPANY_KEYWORDS[self.broker_code])
            if keywords and not any(k.lower() in snap.company.lower() for k in keywords):
                raise WorkerBlocked(
                    f"terminal at {self.terminal_path} is logged in to '{snap.company}', not "
                    f"{broker.name}. Check the terminal paths in .env, or set "
                    f"adapter_config.company_keywords for this broker.")
            if not snap.is_demo and not self.settings.allow_live_account_connection:
                raise WorkerBlocked(
                    f"account {snap.login} on {snap.server} is a REAL-money account. Phase 2 "
                    f"connects to demo accounts only (ALLOW_LIVE_ACCOUNT_CONNECTION=false).")
        self.connected = True
        self.blocked = False
        self._connected_at, self._deep_check = self.now(), True
        self._last_history_sync = None
        self.monitor.reset()
        self._set_status(ConnectionStatus.CONNECTED, None)

    def _upsert_account(self, db: Session, broker: Broker, snap: AccountSnapshot):
        account = db.scalar(select(TradingAccount).where(
            TradingAccount.broker_id == broker.id, TradingAccount.login == snap.login,
            TradingAccount.server == snap.server))
        if account is None:
            account = TradingAccount(
                broker_id=broker.id, login=snap.login, server=snap.server,
                label=f"{broker.name} {'demo' if snap.is_demo else 'LIVE'} {snap.login}",
                currency=snap.currency, trading_enabled=False)
            db.add(account)
            audit(db, AuditCategory.BROKER, self._source, "account_registered",
                  f"New {broker.name} account {snap.login} on {snap.server} ({snap.currency})")
        account.mode = AccountMode.DEMO if snap.is_demo else AccountMode.LIVE
        account.currency = snap.currency
        account.company = snap.company
        account.leverage = snap.leverage
        account.terminal_build = snap.terminal_build
        account.terminal_path = self.terminal_path
        account.last_connected_at = self.now()
        account.is_active = True
        # A terminal holds one login. Older accounts of this broker on this terminal are
        # retired, so their last equity no longer counts in portfolio limits. Their history,
        # signals and audit trail are kept.
        retired = db.scalars(select(TradingAccount).where(
            TradingAccount.broker_id == broker.id, TradingAccount.id != account.id,
            TradingAccount.terminal_path == self.terminal_path, TradingAccount.is_active)).all()
        for old in retired:
            old.is_active = False
            old.trading_enabled = False
            old.connection_status = ConnectionStatus.DISCONNECTED
            audit(db, AuditCategory.BROKER, self._source, "account_retired",
                  f"{broker.name} account {old.login} replaced by {snap.login} on this "
                  f"terminal; excluded from portfolio limits", Severity.WARNING,
                  account_id=old.id)
        db.flush()
        return account

    def _heartbeat(self, db: Session, snap: AccountSnapshot) -> None:
        account = db.get(TradingAccount, self.account_id)
        if snap.trade_allowed != self._trade_allowed:
            if not snap.trade_allowed:
                audit(db, AuditCategory.BROKER, self._source, "algo_trading_off",
                      f"{ALGO_OFF}; orders will be refused", Severity.WARNING,
                      account_id=account.id)
            elif self._trade_allowed is False:
                audit(db, AuditCategory.BROKER, self._source, "algo_trading_on",
                      "Algo Trading is on in the MT5 terminal", account_id=account.id)
            self._trade_allowed = snap.trade_allowed
        account.last_balance = snap.balance
        account.last_equity = snap.equity
        account.last_heartbeat_at = self.now()
        account.connection_status = ConnectionStatus.CONNECTED
        account.last_error = None
        db.add(AccountSnapshotRow(
            account_id=account.id, taken_at=self.now(), balance=snap.balance,
            equity=snap.equity, margin=snap.margin, margin_free=snap.margin_free,
            margin_level=snap.margin_level, profit=snap.profit,
            cash_flow_today=self._cash_flow_today(account)))

    def _cash_flow_today(self, account: TradingAccount) -> Decimal | None:
        """Net deposits/withdrawals since UTC midnight, refreshed at most every 5 minutes."""
        now = self.now()
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        cached = self._cash_flow
        if cached and cached[0] == midnight and now - cached[1] < timedelta(minutes=5):
            return cached[2]
        try:
            rule = rule_for(account.broker)
            std = account.server_utc_offset_min or 0
            # MT5 history filters and returns broker server time; widen, then filter in UTC.
            lo = midnight + timedelta(minutes=offset_at(std, rule, midnight)) - timedelta(hours=2)
            hi = now + timedelta(minutes=offset_at(std, rule, now)) + timedelta(hours=2)
            total = Decimal(0)
            for epoch, amount in self.adapter.cash_flows(lo.replace(tzinfo=None),
                                                         hi.replace(tzinfo=None)):
                t = server_to_utc(datetime.fromtimestamp(epoch, UTC), std, rule)
                if t >= midnight:
                    total += amount
        except Exception:      # unknown is better than wrong; daily loss then uses equity only
            log.exception("%s: could not read cash flows", self.broker_code)
            return cached[2] if cached and cached[0] == midnight else None
        self._cash_flow = (midnight, now, total)
        return total

    def _refresh_symbols(self, db: Session) -> None:
        available = self.adapter.all_symbols()
        instruments = db.scalars(select(Instrument).where(Instrument.is_active)).all()
        for inst in instruments:
            mapping = db.scalar(select(BrokerSymbol).where(
                BrokerSymbol.account_id == self.account_id,
                BrokerSymbol.instrument_id == inst.id))
            if mapping is not None and mapping.mapping_source is MappingSource.MANUAL:
                name = mapping.symbol
            else:
                cand = discover(inst.code, available)
                if cand is None:
                    audit(db, AuditCategory.BROKER, self._source, "symbol_not_found",
                          f"No symbol found for {inst.code.value}; set one manually via "
                          f"PUT /accounts/{self.account_id}/symbols/{inst.code.value}",
                          Severity.WARNING, account_id=self.account_id)
                    continue
                name = cand.spec.symbol
            try:
                spec = self.adapter.symbol_spec(name)
            except BrokerError as exc:
                audit(db, AuditCategory.BROKER, self._source, "symbol_unavailable",
                      f"{inst.code.value} -> {name}: {exc}", Severity.ERROR,
                      account_id=self.account_id)
                if mapping is not None:
                    # Checked and unusable: no history sync, no re-check until next refresh.
                    mapping.trade_mode = SYMBOL_TRADE_MODE_DISABLED
                    mapping.raw_spec = {"error": str(exc)}
                    mapping.spec_updated_at = self.now()
                continue
            if mapping is None:
                mapping = BrokerSymbol(account_id=self.account_id, instrument_id=inst.id,
                                       symbol=spec.symbol, trading_enabled=False,
                                       mapping_source=MappingSource.DISCOVERED)
                db.add(mapping)
                audit(db, AuditCategory.BROKER, self._source, "symbol_mapped",
                      f"{inst.code.value} -> {spec.symbol}", account_id=self.account_id)
            elif mapping.symbol != spec.symbol:
                audit(db, AuditCategory.BROKER, self._source, "symbol_remapped",
                      f"{inst.code.value}: {mapping.symbol} -> {spec.symbol}", Severity.WARNING,
                      account_id=self.account_id)
                mapping.symbol = spec.symbol
            _apply_spec(mapping, spec, self.now())
        db.flush()

    def _sync_history(self, db: Session) -> dict[str, int]:
        account = db.get(TradingAccount, self.account_id)
        mappings = db.scalars(select(BrokerSymbol).where(
            BrokerSymbol.account_id == self.account_id)).all()
        tradable = [m for m in mappings if m.trade_mode != SYMBOL_TRADE_MODE_DISABLED]
        if not tradable:
            return {}

        rule = rule_for(account.broker)
        measured = self.adapter.server_utc_offset_min([m.symbol for m in tradable])
        if measured is not None:
            offset = standard_offset(measured, rule, self.now())
            if offset != account.server_utc_offset_min:
                audit(db, AuditCategory.BROKER, self._source, "server_offset",
                      f"Server time is UTC{measured / 60:+g}h now; standard offset "
                      f"UTC{offset / 60:+g}h, DST rule '{rule}' (was "
                      f"{account.server_utc_offset_min})", account_id=account.id)
                account.server_utc_offset_min = offset
        if account.server_utc_offset_min is None:
            # Without the offset bar times can't be converted to UTC. Wait for live ticks.
            if not self._offset_warned:
                audit(db, AuditCategory.BROKER, self._source, "server_offset_unknown",
                      "Server time offset unknown (market closed?); history sync deferred",
                      Severity.WARNING, account_id=account.id)
                self._offset_warned = True
            return {}
        self._offset_warned = False

        stored: dict[str, int] = {}
        now = self.now()
        for m in tradable:
            for tf in Timeframe:
                last = db.scalar(select(func.max(Candle.open_time)).where(
                    Candle.broker_symbol_id == m.id, Candle.timeframe == tf))
                if last is None:
                    count = INITIAL_BARS[tf]
                else:
                    last = last if last.tzinfo else last.replace(tzinfo=UTC)
                    behind = (now - last).total_seconds() / TF_SECONDS[tf]
                    count = min(INITIAL_BARS[tf], max(RECHECK_BARS if self._deep_check else 10,
                                                      math.ceil(behind) + 3))
                bars = self.adapter.bars(m.symbol, tf, count, account.server_utc_offset_min,
                                         rule)
                if last is not None:
                    self._correct_bars(db, account, m, tf, bars, last, rule, now)
                inserted, rejected = _insert_bars(db, m.id, tf, bars, last,
                                                  account.server_utc_offset_min, rule, now)
                stored[f"{m.symbol} {tf.value}"] = inserted
                if rejected:
                    audit(db, AuditCategory.BROKER, self._source, "bars_rejected",
                          f"{m.symbol} {tf.value}: {len(rejected)} bar(s) rejected, e.g. "
                          f"{rejected[0]}", Severity.WARNING, account_id=account.id,
                          examples=rejected[:5])
        db.flush()
        self._deep_check = False
        if self._settling():
            return stored
        self._run_analysis(db, account, tradable)
        self._run_strategy(db, account, tradable)
        return stored

    def _correct_bars(self, db: Session, account: TradingAccount, m: BrokerSymbol,
                      tf: Timeframe, bars, last: datetime, rule: str, now: datetime) -> None:
        """Replace stored bars whose prices differ from the terminal's, and add bars missing
        between them. Replaced as delete + insert, so the new row id invalidates any cached
        analysis (app/analysis/cache.py)."""
        old = {b.open_time: b for b in bars if b.open_time <= last}
        if not old:
            return
        have = {(t if t.tzinfo else t.replace(tzinfo=UTC)): (i, *(Decimal(str(v)) for v in ohlc))
                for i, t, *ohlc in db.execute(
                    select(Candle.id, Candle.open_time, Candle.open, Candle.high, Candle.low,
                           Candle.close).where(
                        Candle.broker_symbol_id == m.id, Candle.timeframe == tf,
                        Candle.open_time >= min(old)))}
        offset = account.server_utc_offset_min
        wrong, missing = [], []
        for t, b in old.items():
            if bar_problem(t, float(b.open), float(b.high), float(b.low), float(b.close), tf,
                           offset_at(offset, rule, t), now):
                continue                             # never replace a good bar with a bad one
            if t not in have:
                missing.append(b)
            elif any(abs(x - y) > Decimal("0.000001") for x, y in
                     zip(have[t][1:], (b.open, b.high, b.low, b.close), strict=True)):
                wrong.append(b)
        if not wrong and not missing:
            return
        if wrong:
            db.execute(delete(Candle).where(Candle.id.in_([have[b.open_time][0] for b in wrong])))
        _insert_bars(db, m.id, tf, wrong + missing, None, offset, rule, now)
        b = (wrong or missing)[0]
        was = (f", e.g. {b.open_time.isoformat()} close {have[b.open_time][4].normalize():f} -> "
               f"{b.close}") if wrong else f", e.g. {b.open_time.isoformat()}"
        audit(db, AuditCategory.BROKER, self._source, "bars_corrected",
              f"{m.symbol} {tf.value}: {len(wrong)} corrected, {len(missing)} added{was}",
              Severity.WARNING, account_id=account.id,
              corrected=[x.open_time.isoformat() for x in wrong[:20]],
              added=[x.open_time.isoformat() for x in missing[:20]])

    def _protect(self, db: Session) -> None:
        """Trade monitor: reconcile, verify stops, manage, record closes. Runs every cycle
        whatever the controls, news or emergency stop say. A failure is CRITICAL-audited."""
        try:
            self.monitor.run(db, self.account_id, self.adapter, self.now(), self._source)
            db.commit()
        except Exception as exc:
            db.rollback()
            log.exception("%s trade monitor failed", self.broker_code)
            audit(db, AuditCategory.EXECUTION, self._source, "monitor_failed",
                  f"{type(exc).__name__}: {exc}", Severity.CRITICAL, account_id=self.account_id)
            db.commit()

    def _execution_allowed(self, db: Session) -> bool:
        ctl = db.get(TradingControl, 1)
        return bool(self.settings.trading_enabled and ctl and ctl.auto_trading_enabled
                    and not ctl.emergency_stop_active)

    def _execute(self, db: Session, sig) -> None:
        try:
            out = self.execution.execute(db, sig, self.adapter, self.now(), self._source)
            log.info("%s signal %s -> %s (%s)", self.broker_code, sig.id, out.status,
                     out.message)
        except Exception as exc:
            db.rollback()
            log.exception("execution failed for signal %s", sig.id)
            audit(db, AuditCategory.EXECUTION, self._source, "execution_failed",
                  f"signal {sig.id}: {type(exc).__name__}: {exc}", Severity.CRITICAL,
                  account_id=sig.account_id, signal_id=sig.id)
            db.commit()

    def _shadow_risk(self, db: Session, sig) -> None:
        """Size and check a new signal against every risk gate with live terminal data.
        Shadow mode: recorded for review, nothing reserved, no order (Phase 6 enforces)."""
        try:
            with db.begin_nested():
                self.risk.evaluate(db, sig, self.adapter, "shadow", self.now())
        except Exception as exc:
            log.exception("risk evaluation failed for signal %s", sig.id)
            audit(db, AuditCategory.RISK, self._source, "risk_failed",
                  f"signal {sig.id}: {type(exc).__name__}: {exc}", Severity.ERROR,
                  account_id=sig.account_id, signal_id=sig.id)

    def _run_strategy(self, db: Session, account: TradingAccount,
                      mappings: list[BrokerSymbol]) -> None:
        """Evaluate the strategy once per new M5 bar per symbol. Stores confirmed/rejected
        signals; audits a symbol's decision only when it changes. Failures never affect
        data collection."""
        signals.expire_stale(db, self.now())
        release_stale(db, self.now(), timedelta(minutes=self.settings.reservation_timeout_min))
        for m in mappings:
            last_m5 = db.scalar(select(func.max(Candle.open_time)).where(
                Candle.broker_symbol_id == m.id, Candle.timeframe == Timeframe.M5))
            if last_m5 is None:
                continue
            last_m5 = last_m5 if last_m5.tzinfo else last_m5.replace(tzinfo=UTC)
            if self._last_eval.get(m.id) == last_m5:
                continue
            if self._on_close and not self._bars_ready(db, account, m.id, last_m5):
                continue                     # looked at again on the next poll
            try:
                with db.begin_nested():
                    ev = signals.evaluate(db, m, account, self.now(), self.analysis)
                    sig = signals.record(db, m, account, ev, self._source)
                if sig is not None and sig.status is SignalStatus.CONFIRMED:
                    if self._execution_allowed(db):
                        db.commit()              # the signal survives whatever happens next
                        self._execute(db, sig)
                    else:
                        self._shadow_risk(db, sig)
                self._last_eval[m.id] = last_m5
                lag = (self.now() - last_m5).total_seconds() - TF_SECONDS[Timeframe.M5]
                timely = self._timely(last_m5, lag)
                if timely:
                    self.market.metrics.decide_s.append(round(lag, 3))
                outcome = signals.describe(ev.decision)
                self._remember(m.id, ev.decision, outcome, last_m5, lag if timely else None)
                if self._last_decision.get(m.id) != outcome:
                    self._last_decision[m.id] = outcome
                    audit(db, AuditCategory.SIGNAL, self._source, "decision",
                          f"{m.symbol}: {outcome}", Severity.DEBUG, account_id=account.id,
                          stage=getattr(ev.decision, "stage", "signal"))
            except Exception as exc:
                self._failed_eval[m.id] = last_m5
                log.exception("strategy failed for %s", m.symbol)
                audit(db, AuditCategory.SIGNAL, self._source, "strategy_failed",
                      f"{m.symbol}: {type(exc).__name__}: {exc}", Severity.ERROR,
                      account_id=account.id)

    def _run_analysis(self, db: Session, account: TradingAccount,
                      mappings: list[BrokerSymbol]) -> None:
        """Analyse every symbol/timeframe whose newest bar isn't analysed yet. A failure here
        is logged and audited but never affects data collection or connection status."""
        engine = engine_from_db(db)
        for m in mappings:
            for tf in Timeframe:
                self.beat()
                try:
                    with db.begin_nested():
                        analyze_if_stale(db, m, tf, account.server_utc_offset_min,
                                         rule_for(account.broker), engine, self.analysis)
                except Exception as exc:
                    log.exception("analysis failed for %s %s", m.symbol, tf)
                    audit(db, AuditCategory.ANALYSIS, self._source, "analysis_failed",
                          f"{m.symbol} {tf.value}: {type(exc).__name__}: {exc}",
                          Severity.ERROR, account_id=account.id)

    # ---- status -----------------------------------------------------------------------
    @property
    def _source(self) -> str:
        return f"worker:{self.broker_code.value}"

    def _drop_connection(self) -> None:
        # Always shut down: initialize() may have succeeded even if a later step failed.
        self.adapter.disconnect()
        self.connected = False

    def _set_status(self, status: ConnectionStatus, error: str | None) -> None:
        changed = status != self._status
        self._status = status
        with self.Session() as db:
            accounts = self._my_accounts(db)
            for acc in accounts:
                acc.connection_status = status
                acc.last_error = error[:500] if error else None
            if changed:
                severity = {ConnectionStatus.CONNECTED: Severity.INFO,
                            ConnectionStatus.DISCONNECTED: Severity.ERROR,
                            ConnectionStatus.BLOCKED: Severity.CRITICAL}.get(status,
                                                                             Severity.INFO)
                audit(db, AuditCategory.BROKER, self._source, f"connection_{status.value}",
                      error or f"{self.broker_code.value} terminal connected", severity,
                      account_id=accounts[0].id if len(accounts) == 1 else None)
            db.commit()
        if changed:
            log.log(logging.INFO if status is ConnectionStatus.CONNECTED else logging.ERROR,
                    "%s %s %s", self.broker_code, status.value, error or "")

    def _my_accounts(self, db: Session) -> list[TradingAccount]:
        """The account this worker owns; before the first login, every account previously
        seen on this terminal, so a dead terminal still shows up on the dashboard."""
        if self.account_id is not None:
            acc = db.get(TradingAccount, self.account_id)
            return [acc] if acc else []
        return list(db.scalars(select(TradingAccount).join(Broker).where(
            Broker.code == self.broker_code,
            TradingAccount.terminal_path == self.terminal_path)).all())


def _apply_spec(m: BrokerSymbol, spec, now: datetime) -> None:
    m.digits = spec.digits
    m.contract_size = spec.contract_size
    m.tick_size = spec.tick_size
    m.tick_value = spec.tick_value
    m.volume_min = spec.volume_min
    m.volume_max = spec.volume_max
    m.volume_step = spec.volume_step
    m.stops_level_points = spec.stops_level_points
    m.freeze_level_points = spec.freeze_level_points
    m.profit_currency = spec.profit_currency
    m.margin_currency = spec.margin_currency
    m.trade_mode = spec.trade_mode
    m.description = spec.description[:100] if spec.description else None
    m.raw_spec = spec.raw
    m.spec_updated_at = now


def _insert_bars(db: Session, broker_symbol_id: int, tf: Timeframe, bars, after,
                 standard_offset_min: int, rule: str,
                 now: datetime) -> tuple[int, list[str]]:
    """Insert new valid bars. Returns (inserted, rejection reasons)."""
    rows, rejected = [], []
    for b in bars:
        if after is not None and b.open_time <= after:
            continue
        problem = bar_problem(b.open_time, float(b.open), float(b.high), float(b.low),
                              float(b.close), tf,
                              offset_at(standard_offset_min, rule, b.open_time), now)
        if problem:
            rejected.append(f"{b.open_time.isoformat()} {problem}")
            continue
        rows.append({"broker_symbol_id": broker_symbol_id, "timeframe": tf,
                     "open_time": b.open_time, "open": b.open, "high": b.high, "low": b.low,
                     "close": b.close, "tick_volume": b.tick_volume,
                     "spread_points": b.spread_points})
    if not rows:
        return 0, rejected
    if db.bind.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    stmt = insert(Candle).on_conflict_do_nothing(
        index_elements=["broker_symbol_id", "timeframe", "open_time"]).returning(Candle.id)
    return len(db.execute(stmt, rows).all()), rejected  # duplicates skipped, not counted


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MT5 broker worker (read-only, Phase 2)")
    parser.add_argument("--broker", required=True, choices=[b.value for b in BrokerCode])
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    args = parser.parse_args(argv)

    from app.core.config import get_settings
    from app.core.logging import configure_logging
    from app.db.session import SessionLocal

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_dir,
                      filename=f"worker-{args.broker.lower()}.log")
    from app.ops.move import retired
    if why := retired():
        log.error(why)
        return 3
    path = settings.terminal_path(args.broker)
    if not path:
        log.error("%s_MT5_TERMINAL_PATH is not set in .env", args.broker)
        return 2
    try:
        import MetaTrader5 as mt5
    except ImportError:
        log.error("MetaTrader5 package missing: pip install MetaTrader5")
        return 2

    from app.brokers.mt5_adapter import MT5Adapter

    live = Liveness(liveness_path(args.broker))
    live.beat()
    adapter = MT5Adapter(live.wrap(mt5), path, settings.mt5_connect_timeout_ms,
                         allow_live_orders=settings.live_trading_allowed,
                         auto_launch=settings.mt5_auto_launch)
    worker = BrokerWorker(BrokerCode(args.broker), adapter, SessionLocal, settings,
                          beat=live.beat)
    if args.once:
        status = worker.tick()
        worker._drop_connection()
        print(f"{args.broker}: {status.value}")
        return 0 if status is ConnectionStatus.CONNECTED else 1
    stop = threading.Event()
    try:
        worker.run_forever(stop)
    except KeyboardInterrupt:
        stop.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
