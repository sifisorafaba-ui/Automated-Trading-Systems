# Architecture and database design (Phases 1–10)

## Moving between computers

`scripts/prepare_move.ps1` and `setup_pc.ps1` (shared helpers in `common.ps1`) use `app/ops/move.py`.
`data/RETIRED.txt` stops the supervisor and workers of a retired copy. The execution engine also
refuses new trades while a position with our magic number is not in its own database, and a restored
database continues its trade numbers 1,000 higher. `requirements.lock.txt` pins the tested versions;
`docker-compose.yml` has a fixed project name, so the container name doesn't depend on the folder.

## Redesign Phase 7: validation

* `docs/DEMO_TEST_PLAN.md` holds the stages, pass mark and release gate, written before the test.
* Spread gate: without a configured limit, the spread may not exceed `RISK_MAX_SPREAD_MULT` x the
  symbol's median over the newest 500 M5 bars.
* An order filled at or beyond its stop is always closed, whatever stop the broker shows.
* `app/validation/forward.py`: start mark (`--start`), running time and interruptions.
  `readiness.py`: checks for an edge, single submission and the failure drills.
* `tests/test_failure_drills.py`: two complete workers on simulated terminals.

## Redesign Phase 6: strategy controls, diagnostics and speed

* **Strategy switch.** `strategy_controls` (migration 0009), one row per strategy; no row = off.
  Checked in the `controls` risk gate and again just before sending, in addition to the global,
  account and instrument switches. Changed with `PUT /strategies/{name}/trading` (operator role,
  audited with the old and new value and the reason). `strategy_settings.is_active` is not used.
* **Registry.** `app/strategies/registry.py` lists every strategy and whether it may ever trade.
  That is a code decision made after validation: `early_entry` failed its test, so the dashboard
  can't enable it and the risk engine refuses it even if its row says on.
* **Live status.** Each worker overwrites `live_status` rows every slow cycle and after each
  decision: last tick, last decision with its inputs, timing metrics. For the dashboard only;
  nothing reads it to trade, and a failure to write it never disturbs the worker.
* **Plain words.** `app/services/explain.py` turns decision codes and rejection reasons into
  sentences. Unknown codes are shown as they are. The recorded reason stays on the signal.
* Endpoints: `GET /strategies`, `/dashboard/diagnostics`, `/dashboard/latency`, `/system/config`.
  Dashboard pages: Live status, Strategies; System shows speed and versions.

## Redesign Phase 5: arbitration, shared risk and order reconciliation

Where this differs from "Phase 6 additions" and "15 gates" further down, this section is right.

* **One trade per setup.** `trading_signals.opportunity_key` = symbol, direction, setup type and
  setup bar, the same for every strategy. The risk gate `arbitration` runs inside the risk lock:
  the first strategy to reserve wins, the other signal becomes `superseded` with the winner's
  trade, signal and strategy in the reason. A partial unique index on `trades` backs it up. Only
  a trade the broker definitely refused leaves the setup free. Migration 0008.
* **An order is sent at most once.** `PENDING` = never sent. `SUBMITTED` and an `order_sending`
  event are committed before the broker is contacted. Only known refusal codes release the risk;
  a timeout, no answer, an unknown code or an exception is unclear, and the monitor looks for
  the order (`MT5Adapter.order_trace`: working orders, deals, order history) by ticket or by the
  comment `ats:<trade id>`. No trace for `SUBMITTED_TIMEOUT_MIN` while connected = FAILED. A
  position that appears after that is adopted and protected again, with a CRITICAL alert.
* **Last look** before sending: an emergency stop pressed meanwhile, or more than
  `ORDER_MAX_PREPARE_S` since the price was checked, means nothing is sent.
* **Risk lock.** Every terminal call happens before the PostgreSQL advisory lock, and waiting for
  it is limited (`RISK_LOCK_TIMEOUT_MS`), so a frozen terminal can't block the other broker. The
  reservation is linked to its trade at once; only that trade's outcome can release it.
* **Combined limits fail closed** on different account currencies, an unknown balance, another
  active account's balance older than `RISK_MAX_SNAPSHOT_AGE_S`, or a retired account that still
  has open risk. New gate `quote_fresh` (`RISK_MAX_QUOTE_AGE_S`). There is no currency
  conversion: accounts in different currencies cannot trade together.
* **A trade is closed only when the broker's deals show it.** A failed or empty position call is
  never read as "closed". Position and deal times are converted from broker time to UTC.
* **Monitor.** Each trade is checked and saved separately, so one failure doesn't stop the others.
* **Frozen worker.** `app/brokers/liveness.py`: each terminal call touches `data/liveness/*.txt`;
  the supervisor kills and restarts a worker with no activity for `WORKER_HANG_S`.
* `trades.management_state.stage_ms` holds the time spent in each step of an order.

## Redesign Phase 3: strict strategy on bar close

After each fast poll the worker evaluates any symbol with a new completed M5 bar, once every
other timeframe that closed at the same moment has arrived (`_decide_on_close`, `_bars_ready`).
The 300 s cycle is the fallback. `STRATEGY_ON_BAR_CLOSE=false` restores the previous timing.

## Redesign Phase 2: incremental analysis

`app/analysis/cache.py` reuses a timeframe's frame and analysis only while a fingerprint of the
stored bars, the engine version and parameters, and the server-time rule all match. PostgreSQL
is checked on every use, so reuse never depends on age. `ANALYSIS_CACHE=false` disables it.

## Redesign Phase 1: market monitoring (see docs/REDESIGN_TRACKER.md)

* The worker has two cadences:
  * **slow cycle** every `WORKER_HEARTBEAT_S`: heartbeat, trade protection first, symbols, and every `WORKER_HISTORY_REFRESH_S` the full bar catch-up, analysis and strategy;
  * **fast poll** every `MARKET_POLL_S`: `app/brokers/market_monitor.py`.
* `MT5Adapter.latest_tick()` returns a `MarketTick`: bid/ask, broker tick time in UTC (ms precision when available), age, and the terminal call duration. `forming_bar_open()` gives the open time of the bar still forming.
* Bars are detected from ticks. The next bar of a timeframe is due when a tick arrives at or after the close of the bar following the last stored one. The monitor then fetches only the newest completed bars and inserts them through the worker's `_insert_bars`: same validation, same unique key, duplicates ignored.
  * A bar the terminal hasn't built yet is retried with a 1–30 s back-off.
  * A bar the broker never formed is resolved from the forming bar.
* Metrics are kept in memory and logged every `MARKET_METRICS_LOG_S`: poll duration, tick call duration, tick age, bar close→stored delay per timeframe, fetches and misses.
* `MARKET_FAST_SYNC=false` restores the previous single-cadence worker.

## Phase 10 additions: validation, operations and readiness

* `app/validation/forward.py`: the demo forward-test report. It covers:
  * closed demo trades in R, with the backtest's statistics and consistency against the latest backtest;
  * execution quality: slippage, stop-confirmation time, partial fills, rejections, emergency closes, risk per trade, duplicate tickets;
  * the signal funnel;
  * **parity**: the Stage A replay run over the same period, matched signal by signal against what the live worker produced. Replay-only signals during worker downtime are separated out.
* `app/validation/readiness.py`: spec 13.1 checklist plus operations and security checks (PASS / FAIL / PENDING / WARN with evidence), also served at `GET /validation/readiness` and on the dashboard Validation page. It never enables anything.
* `app/services/alerts.py`: run by the supervisor. It alerts on critical audit events, worker exits, silent accounts while markets are open, and database outages. Alerts go to `logs/alerts.log`, plus optional desktop notifications and a webhook.
* `scripts/backup_db.ps1` / `restore_db.ps1`: verified `pg_dump` archives with rotation; a guarded restore.
* `app/news/providers/official_us.py`: the economic calendar from official US agency schedules (BLS/BEA iCalendar and release pages, Census, FOMC). It uses curated impacts, a per-source 6-hour cache with fallback, and can be combined with the CSV provider (`NEWS_PROVIDER=official,csv`).
* `docs/OPERATIONS.md`: runbook for daily operation, emergency stop, recovery and Windows VPS deployment.

## Phase 9 additions: backtesting and validation

* `app/backtest/history.py`: read-only backfill from the terminals, month by month (`copy_rates_range`),
  through the same bar validation and server-time conversion as live data.
* Stage A `app/backtest/signals.py`: bar-by-bar replay on completed bars only, the live
  1,500-bar analysis window, lazy cached analyses (M15/M5 are analysed only when D1/H4/H1
  agree), several strategy variants per pass, results cached in `data/backtests/signals`.
  The strategy now checks freshness and HTF alignment before touching M15/M5 analyses (same
  decisions; order of evaluation only).
* Stage B `app/backtest/simulator.py`: next-bar-open fills, spread on the ask side, slippage,
  gap fills, stop-first on ambiguous bars, broker tick value sizing, commission, swap (MT5
  swap modes points/currency/deposit; triple on rollover3days), the live risk rules, and
  break-even / ATR trailing.
* `app/backtest/metrics.py`: expectancy with a 95% bootstrap interval and t-statistic,
  profit factor, drawdown, streaks, breakdowns, and a cautious plain-language verdict.
* `app/backtest/run.py`: in-sample / out-of-sample split (variant chosen on in-sample only,
  min 30 trades), walk-forward folds, reports in `reports/backtest-acc<id>-<time>/`.
* Limits: tick value uses today's USD/ZAR rate; the bar spread is MT5's recorded spread;
  news blackouts are not applied historically (no historical calendar).

## Phase 8 additions: dashboard and login

* Login (`app/api/auth.py`, `app/auth/`): users table (migration 0006) with scrypt password
  hashes; HMAC-signed session tokens in an HttpOnly, SameSite=Strict cookie (or a Bearer token
  for scripts); roles `viewer` (read) and `operator` (every endpoint that changes state).
  Users are re-read on each request; 5 failed logins lock a username for 5 minutes; every
  change is audited under the username. `/health` and `/auth/login` are the only public routes.
* Dashboard endpoints (`app/api/dashboard.py`): `/dashboard/overview`, `/dashboard/market`,
  `/trades`, `/trades/performance`, `/system/status`, `/audit`. The trade monitor stores each
  open position's live price and P/L so the dashboard never talks to MT5.
* React dashboard (`dashboard/`, Vite + TypeScript, TradingView Lightweight Charts), built into
  `dashboard/dist` and served by the API at `/dashboard/`. Polls every 5–30 s.
* Deposits/withdrawals (migration 0007, `account_snapshots.cash_flow_today`): the worker sums
  MT5 balance/credit/correction/bonus deals since UTC midnight; daily loss is measured from
  start-of-day equity plus that, so a top-up can't hide a loss or a withdrawal fake one.
  Drawdown from peak is still affected by withdrawals.
* `scripts/start_trading.ps1`: starts Docker, the database, workers and API in their own
  windows so closing an editor/terminal tab no longer stops trading.

## Phase 7 additions: economic calendar and news blackouts

* `app/news/classify.py`: impact normalised (High/3/***/bull3 → high …); category from the
  title (rates, central_bank, inflation, employment, growth, other); affected instruments (any
  USD event → XAUUSD, US30, NAS100; non-USD only if about gold; provider tags kept); blackout
  window = max(risk limits' before/after, category minimum: rates/central bank 30/60,
  jobs/inflation 30/45).
* `app/news/service.py`: upsert by (provider, event id) so reschedules and released actuals
  update; `blackout()` (HIGH impact only); `upcoming()`; `context()` (next high-impact event,
  blackout state) — saved into each signal's decision inputs.
* Providers: `NewsProvider.fetch_calendar(start, end)`. Implemented: CSV (`providers/csv_file.py`)
  and manual API/CLI import. A licensed feed (Investing.com licence or other) is one more class.
  No scraping.
* `app/news/worker.py`: refresh loop, started by the supervisor when `NEWS_PROVIDER` is set.
* Risk gate `news_blackout` now uses the service; with a provider configured it also blocks
  entries when the calendar has not refreshed for `NEWS_MAX_AGE_HOURS` (no data ≠ no news).
* API: `GET /news/upcoming`, `GET /news/status`, `POST /news/events`. Times are stored and
  compared in UTC and shown in local time as well.

## Phase 6 additions: execution and trade monitoring

* Two keys: `TRADING_ENABLED=true` in `.env` (workers, read at start) AND
  `POST /controls/enable`. Without both, signals only get shadow risk decisions.
* `app/brokers/mt5_adapter.py`: `check_order`, `send_order` (stop-loss and take-profit in the
  request, magic number, comment `ats:<trade id>`), `modify_protection` (refuses to remove a
  stop), `close_position`, `find_position`, `position_deals`. Every order call re-reads the
  account and refuses a non-demo account unless `LIVE_TRADING_ALLOWED`.
* `app/execution/engine.py`: duplicate checks → risk engine (enforce, reserves risk) → trade
  row saved PENDING → `order_check` → `order_send` → find the actual position → verify the
  broker stop → OPEN, reservation ACTIVE, signal EXECUTED. Rejections release the risk;
  timeouts/no response leave the trade SUBMITTED for the monitor.
* `app/execution/protection.py`: a stop at our level or tighter is accepted (tighter is
  recorded); missing or looser is re-attached; if that fails twice the position is closed and a
  CRITICAL audit raised; a failed close is retried every cycle (status UNPROTECTED). A fill at
  or beyond the stop (gap) is closed the same way.
* `app/execution/monitor.py` (every 15 s, regardless of controls): adopts late positions,
  marks SUBMITTED orders with no position after 3 min as FAILED, re-verifies every stop,
  break-even and ATR trailing (stops only tighten, broker minimum distance respected; both off
  by default in `strategy_settings.trade_management`; partial close not implemented), records
  closes from broker deals (reason, P/L incl. commission/swap, R multiple) and releases the
  risk; reports positions with our magic number but no trade record (never touches them);
  executes close-all.
* Schema: migration 0004 (close-all request on `trading_controls`), 0005 (the stop-side check
  now applies to `initial_stop_loss`, so break-even/trailing can move the current stop past the
  entry).
* `app/execution/smoke.py`: demo-only end-to-end order test with its own magic number.
* Found by the simulated-broker tests: MT5's `order_check` result has no order/price fields
  (the adapter read them and would have crashed on every pre-check).

## Phase 5 additions: risk management and position sizing

* `app/risk/sizing.py`: volume = (equity × risk %) ÷ (broker-calculated loss per lot from entry
  to stop, widened by the slippage allowance, plus commission), rounded down to the volume
  step, re-priced, capped at the broker maximum. Rejected if the minimum volume exceeds the
  budget, or if the broker reports no loss at the stop (a just-started terminal can return 0
  until its data syncs).
* `app/risk/engine.py`: 15 gates in order — controls, settings approved, signal state, news
  blackout, spread, live price vs levels, live R:R, sizing, open trades (portfolio and per
  instrument/account), consecutive-loss lockout (lifts at the next UTC day), daily loss and
  drawdown (account and portfolio; day = UTC), portfolio open risk (2% cap), correlated risk
  (US30+NAS100, or one instrument at both brokers, same direction; 1.5% cap), margin (≤ 50% of
  free margin). All gates are evaluated and stored in `risk_decisions.checks`.
* Modes: `shadow` (controls and approval reported but not enforced; nothing reserved) — the
  worker runs this on every new confirmed signal with live terminal data; `enforce` (Phase 6)
  — an approved decision reserves the risk in `risk_reservations` under a PostgreSQL advisory
  lock so the two workers cannot both use the same portfolio headroom.
* Reservations: RESERVED → ACTIVE (`activate`, when a trade is verified) → RELEASED
  (`release`); RESERVED with no trade after 5 minutes → RELEASED (`release_stale`).
* API: `GET /risk/status`, `GET /risk/decisions`, `PUT /risk/limits` (new unapproved
  version), `POST /risk/limits/{id}/approve`.
* Verified on the real demo terminals (2026-12-14): broker loss per lot matched tick-size ×
  tick-value maths within 0.1%; sized trades risked 0.97–0.999% of equity. RCG's index
  contracts (100 units, min 0.1 lot) need about R2.4M equity to trade at 1% with a 1-ATR stop.

## Phase 4 additions: multi-timeframe strategy and signals

* `app/analysis/mtf.py`: combines D1/H4/H1 bias. `strict` (default): all three agree;
  `h4_h1`: H4 and H1 agree and D1 is not opposite. Otherwise no trade.
* `app/strategies/mtf_price_action.py` (rules `mtf-1.0`): data fresh → HTF aligned → M15 setup
  (`bos_retest` or `zone_rejection` within the last 12 M15 bars) → M5 trigger (pattern in the
  trade direction + close beyond EMA20) → levels. Entry = M5 close (+ spread for BUY). Stop =
  setup extreme ± 0.25 M15 ATR (+ spread for SELL), at least 0.5 M15 ATR and the broker minimum,
  at most 2 H1 ATR. Target = 3R, else 2R, if reached before the nearest H4/H1 zone or
  reference level. SELL is evaluated on mirrored prices so both directions share one code path.
  Parameters: code defaults overridden by `strategy_settings.parameters`; the effective set is
  saved in every signal.
* `app/strategies/service.py`: runs the strategy for a symbol, stores CONFIRMED and REJECTED
  signals (`a<account>:<uid>`, one per setup) with links to the five `market_analysis` rows
  used; a newer confirmed signal supersedes older ones; unused confirmed signals expire after
  10 minutes. No-trade decisions are not stored; the worker audits a symbol's decision only
  when it changes.
* The worker evaluates each symbol once per new M5 bar, after analysis. Errors are audited
  (`strategy_failed`) and never affect data collection.
* `app/strategies/replay.py`: bar-by-bar replay over stored history without look-ahead, with a
  rough stop-or-target-first outcome. Not the Phase 9 backtest.
* Performance: indicators use pandas' C smoothing (seeded identically), and swing and zone
  scans are vectorised: 0.034 s per analysis instead of 0.175 s. Recomputing the 15 stored
  analyses gave identical results.

## Phase 3 additions: market data quality and technical analysis

* `app/market_data/service.py`: `load_frame` (bars → DataFrame), `bar_problem` (applied by
  the worker before storing: positive prices, high ≥ low, open/close inside the range, aligned
  open time, bar complete), `quality_report` (gaps classified weekend / session_break /
  suspicious, invalid bars, misaligned times, range spikes), `is_fresh`.
* `app/market_data/servertime.py`: broker server time → UTC with **daylight saving**. Rule per
  broker in `brokers.adapter_config.server_dst`: RCG `us` (UTC+2 winter, UTC+3 while the US is on
  DST), Exness `none` (UTC+0). `trading_accounts.server_utc_offset_min` stores the *standard*
  offset. RCG's rule was confirmed from stored data: its US-open volume spike sat at the same
  stored hour in summer and winter, while Exness's moved by an hour as true UTC should.
* `app/market_data/sessions.py`: Asia / London / New York / US cash sessions in local time
  zones (DST-correct). The MT5 Python API does not provide session times.
* `app/analysis/indicators.py`: EMA 20/50/200, RSI 14, ATR 14, MACD 12/26/9 (SMA-seeded,
  Wilder smoothing for RSI/ATR, NaN during warm-up).
* `app/analysis/structure.py`: swing points (known only `k` bars later), HH/HL/LH/LL labels,
  BOS / CHoCH on closes, bias (neutral / bullish / bearish / ranging).
* `app/analysis/zones.py`: swing-cluster S/R zones with break and retest times; previous
  broker-day and broker-week high/low; last completed session highs/lows.
* `app/analysis/patterns.py`: engulfing, pin bar, rejection, momentum (+ breakout flag).
* `app/analysis/engine.py` (`ta-1.0`) combines them; parameters come from the latest
  `mtf_price_action` strategy version. `app/analysis/service.py` stores one `market_analysis`
  row per symbol/timeframe/bar (full snapshot in JSON) and replaces `support_resistance` rows.
* The worker analyses every symbol/timeframe whose newest bar has no analysis yet. Analysis
  errors are audited (`analysis_failed`) and never affect data collection or connection status.
* No look-ahead is enforced by tests: indicators and structure computed on the first N bars
  equal the first N results computed on all bars.

## Phase 2 additions

* `app/brokers/mt5_adapter.py`: read-only `MT5Adapter`. Every order-changing method raises
  `OrderPlacementDisabled`.
* `app/brokers/symbols.py`: ranks a broker's symbol list against aliases per instrument
  (XAUUSD/GOLD, US30/DJ30/WS30…, NAS100/USTEC/US100…). Dated/futures contracts, disabled
  symbols and non-USD quotes are never auto-picked. Manual mappings always win.
* `app/brokers/worker.py`: one process per broker. Connect → safety checks (demo only,
  correct broker) → heartbeat → symbols → completed-bar history, with backoff on failure.
* `app/brokers/supervisor.py`: starts both workers as OS processes and restarts crashes.
* Schema (migration 0002): `trading_accounts` gains connection health
  (`connection_status`, `last_heartbeat_at`, `last_error`, `company`, `leverage`,
  `terminal_build`, `server_utc_offset_min`); `broker_symbols` gains `mapping_source`,
  `trade_mode`, `description`; new `account_snapshots` (balance/equity history for daily-loss
  and drawdown limits).
* **Time handling:** MT5 bar times are broker server time. The worker measures the offset
  from a live tick (rounded to 30 min, only from ticks < 90 s old) and stores bars in UTC. No
  offset yet → no bars stored, rather than mis-timed bars.

## Process topology

```
                 ┌─────────────────────────── API / Dashboard (FastAPI now, React Phase 8)
                 │                                   │ controls, status (no trading logic)
                 ▼                                   ▼
          ┌──────────────┐   signals / risk    ┌──────────────┐
          │ Orchestrator │◄──reservations────► │  PostgreSQL  │◄── audit_events from every component
          └──────┬───────┘                     └──────────────┘
        ┌────────┴────────┐
        ▼                 ▼
 ┌─────────────┐   ┌─────────────┐      one process per MT5 terminal: the MetaTrader5
 │ RCG worker  │   │Exness worker│      package binds a process to a single terminal, and
 │ (MT5 term.) │   │ (MT5 term.) │      a crash in one must not affect the other.
 └─────────────┘   └─────────────┘
```

## Components → code

| # | Component | Package | Contract |
|---|---|---|---|
| 1 | Market Data Service | `app/market_data` | `MarketDataService` |
| 2 | News Service (authorised provider) | `app/news` | `NewsProvider`, `NewsService` |
| 3 | Technical Analysis Engine | `app/analysis` | `TechnicalAnalyzer` |
| 4 | Multi-Timeframe Analysis Engine | `app/analysis` | `MultiTimeframeAnalyzer` |
| 5 | Trading Signal Engine | `app/strategies` | `Strategy` → `SignalCandidate \| NoTrade` |
| 6 | Risk Management Engine | `app/risk` | `RiskEngine` → `RiskDecision` |
| 7 | MT5 Integration Service | `app/brokers` | `BrokerAdapter` |
| 8 | Trade Execution Engine | `app/execution` | `ExecutionEngine` |
| 9 | Trade Monitoring Service | `app/execution` | `TradeMonitor` |
| 10 | Database and Reporting | `app/models`, `app/services/reporting.py` | `audit()`, `performance()` |
| 11 | Dashboard / UI | `app/api`, `dashboard/` | REST endpoints |

Analysis and strategy code is pure (DataFrame in, dataclass out; no clock, no I/O) so live
trading, backtests and tests run identical logic.

## Decision pipeline

```
completed bars ─► TA per TF ─► MTF view (D1/H4/H1 aligned?) ─► strategy (M15 setup + M5 trigger)
   │                                                                 │ NoTrade(reason) → audit
   ▼                                                                 ▼
stale? → stop                         RiskEngine gates (controls, news blackout, spread, R:R,
                                      1% sizing, caps, lockouts, daily loss, drawdown, portfolio
                                      2%, margin) → reserve risk atomically
                                                                     ▼
                                      Execution: order_check → order_send with SL/TP →
                                      verify position + SL → persist → activate reservation
                                      (SL not confirmed → UNPROTECTED → re-attach or close → alert)
```

## Tables

| Table | Purpose | Key integrity rules |
|---|---|---|
| `brokers` | RCG, Exness | unique code |
| `trading_accounts` | MT5 login/server/currency/mode; **no passwords** | unique (broker, login, server); `trading_enabled` default **false** |
| `instruments` | canonical XAUUSD / US30 / NAS100 | unique code |
| `broker_symbols` | per-account symbol name + contract spec (filled by Phase 2 discovery), max spread/slippage | unique (account, instrument), (account, symbol); `trading_enabled` default **false** |
| `market_data` | completed OHLC bars, UTC | unique (symbol, TF, open_time); high ≥ low |
| `market_analysis` | per-TF bias, structure, BOS/CHoCH, indicators, snapshot | unique (symbol, TF, bar, analyzer version) |
| `support_resistance` | zones with source, strength, break/retest times | low ≤ high |
| `strategy_settings` | versioned parameters + trade management (BE/trailing/partial/time) | unique (name, version) |
| `trading_signals` | direction, per-TF bias, M15/M5 confirmations, entry/SL/TP/R:R, status, rejection reason, decision snapshot | unique `signal_uid`; SL and TP on correct side of entry |
| `signal_analysis_links` | which analyses produced a signal | PK (signal, analysis) |
| `trades` | lifecycle, tickets, fill, SL/TP, risk, P/L, R multiple | **SL NOT NULL and on correct side**; unique (account, signal) and (account, position ticket) |
| `trade_events` | append-only: submit, fill, SL verified, modifications, close, raw broker responses | FK to trade |
| `risk_settings` | versioned portfolio/account limits; `approved` flag | scope/account consistency; 0 < risk ≤ 5% |
| `risk_reservations` | risk held per signal → per open position | unique (account, signal); amount > 0 |
| `news_events` | calendar events, UTC, impact, affected instruments | unique (provider, event id) |
| `audit_events` | analysis, signals, rejections, risk decisions, broker responses, operator actions | append-only |
| `trading_controls` | global auto-trading / emergency stop / mode | single row (`id = 1`) |

Defence in depth: the mandatory-stop and duplicate-order rules live in the schema as well as
in code, so even a bug in the execution engine cannot record a trade without a stop or open a
second trade from the same signal.

## Controls semantics

* Auto-trading defaults **off**. `POST /controls/enable` returns 409 until
  `EXECUTION_ENGINE_READY` is set (Phase 6), while an emergency stop is active, or in live mode
  without `LIVE_TRADING_ALLOWED=true`.
* Emergency stop blocks new entries immediately; it does **not** close positions (separate,
  explicit action). Reset leaves auto-trading off.
* Every control action — including refused ones — is written to `audit_events`.
