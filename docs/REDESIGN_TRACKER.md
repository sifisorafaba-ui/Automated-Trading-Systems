# Redesign progress tracker

Plan: *Automated Trading System — Redesign & Implementation Plan* (14 December 2026, Word
document supplied by the operator). This file is the plan's Section 11 (progress tracker) and
Section 12 (session handover log), kept in the repository so it moves with the code. Update it
at the end of every session. A phase is complete only when its acceptance checks pass.

Approved direction (plan section 1):
- Keep the existing **strict-entry** strategy unchanged.
- Add a separate, versioned **early-entry** strategy that triggers intrabar.
- Both strategies share signal arbitration, risk, execution and monitoring.
- Balance speed and safety: speed up data, analysis and execution; never weaken risk gates.
- Demo only.

## Status

| Phase | Status | Completion evidence / notes |
|---|---|---|
| 0 — Baseline | **COMPLETE** (14 Dec 2026) | Repository = ZIP (1,144 files identical). Versions and configuration recorded. DB backup `backups/trading-20261214-194954.dump`. 287 tests passing. Latency measured. README corrected. Branch `redesign/phase-1-market-monitoring`, commit `ed64567`. |
| 1 — Market monitoring | **COMPLETE** (15 Dec 2026) | Commit `49ba9c1`. 303 tests pass. Live run on both demo terminals, 07:40–08:12 UTC: M5 close→stored median 1.27 s (was about 280 s), no duplicate, rejected or missing bars. See session record 3, including a 5-minute RCG server outage during the run. |
| 2 — Incremental analysis | **COMPLETE** (15 Dec 2026), live | 314 tests pass. 3,600 real M5 steps replayed across six symbols: cached and full evaluation identical at every step. Evaluation about 300 ms → 107 ms in that replay. See session record 4. |
| 3 — Strict strategy integration | **COMPLETE** (15 Dec 2026), live, merged to `main` | Strict strategy evaluated on each completed M5 bar; rules unchanged. 338 tests pass. Old and new workers compared on 4,167 decisions: 169 of 169 signals identical, 9 decisions differ and all 9 are refusals at the daily break. See session record 5. |
| 4 — Early-entry strategy | **COMPLETE** (15 Dec 2026); strategy **failed**, stays off | All plan tasks done. Six variants tested with costs on M1 bars; the chosen one failed its pass mark. Not connected to the worker. 371 tests pass. See session record 8. Branch `redesign/phase-4-early-entry`, merged to `main`. |
| 5 — Arbitration/risk/execution | **COMPLETE** (15 Dec 2026), live | Branch `redesign/phase-5-execution-safety`, commit `850aab0`, merged to `main`. 422 tests + 14 PostgreSQL concurrency tests pass. Migration 0008 installed. Live acceptance 17:13–17:44 UTC. No real order has gone through the new code yet. See session record 9. |
| 6 — Dashboard/metrics | **COMPLETE** (15 Dec 2026), live | Branch `redesign/phase-6-dashboard`, commit `a6935d8`, merged to `main`. 449 tests + 14 PostgreSQL tests pass. Migration 0009 installed. Live acceptance 18:22–18:43 UTC. See session record 10. |
| 7 — Demo validation/release | IN PROGRESS | Failure drills, readiness checks and test rules done (`docs/DEMO_TEST_PLAN.md`). The long demo run starts on the operator's personal PC or VPS. See session record 11. |

## Current checkpoint

| Field | Value |
|---|---|
| Current phase | Phase 7 — Demo forward validation and release gate |
| Current task | Move to the computer the bot will stay on, then stage 1 of the demo test plan. |
| Last completed task | Phase 6 (session record 10). |
| Last test run | 15 Dec 2026, full suite and `ruff check app tests` |
| Test result | 493 passed, 15 skipped (PostgreSQL: last run 15 Dec, 14 passed; not repeated since the spread limit was added, one new test never run); ruff clean |
| Current branch / commit | `main` contains Phases 0–6. The live workers run `a6935d8` from `C:\dev\Automated-Trading-System`; `main` adds only a display fix for decision speed and notes. |
| Files changed in latest session | `docs/` only; scripts in `data/research/scripts/` (git-ignored) |
| Known blockers | Phase 7 needs the bot to run without gaps; on this PC it stops whenever the PC is off. |
| Next exact action | Put this code on the old computer, run `prepare_move.ps1`, then `setup_pc.ps1` on the personal PC (`docs/MOVING.md`), then stage 1 of the demo test plan. |
| Last updated | 16 December 2026 (session record 11) |

## Phase 0 evidence

**Repository vs uploaded archive.** `Automated-Trading-Systems-main.zip` has 1,144 files and
the repository HEAD (`main` @ `2e33b6b`) has 1,144 files. The content is identical (line
endings normalised). The working tree was clean when checked.

Hygiene findings:
- `dashboard/node_modules` (983 files) and `dashboard/dist` are committed. `node_modules` should be ignored and untracked.
- No secrets, `.env`, database dumps, `data/`, `logs/` or `reports/` are tracked.

**Versions.**

| Component | Version |
|---|---|
| Python | 3.13.17 |
| fastapi | 0.167.0 |
| uvicorn | 0.56.0 |
| SQLAlchemy | 2.1.10 |
| alembic | 1.20.1 |
| psycopg | 3.3.10 |
| pydantic | 2.14.4 |
| pydantic-settings | 2.16.4 |
| pandas | 3.1.2 |
| numpy | 2.5.5 |
| MetaTrader5 | 5.0.6231 |
| pytest | 9.2.0 |
| ruff | 0.17.7 |
| Node | 26.13.1 |

Other components:
- PostgreSQL 16 runs in Docker on 127.0.0.1:5433.
- Alembic is at head (migrations 0001–0007).

**Configuration (no secrets).**

| Setting | Value |
|---|---|
| `TRADING_ENABLED` | true |
| `TRADING_MODE` | demo |
| `LIVE_TRADING_ALLOWED` | false |
| `ALLOW_LIVE_ACCOUNT_CONNECTION` | false |
| Risk limits | 1% per trade, daily loss 3%, drawdown 10%, combined open risk 2%, max 4 open, 1 per instrument, 3 consecutive losses, min R:R 2 |
| `WORKER_HEARTBEAT_S` | 15 |
| `WORKER_HISTORY_REFRESH_S` | 300 |
| `MT5_AUTO_LAUNCH` | false |
| `NEWS_PROVIDER` | official |
| `ALERT_DESKTOP` | true |
| Database password | still the local default (readiness WARN) |

**Measured latency (the reason for Phase 1).** Delay from an M5 bar's close to the bar being
stored, over the live worker runs on 14 Dec. Six symbols, about 44 bars each:

| | min | median | p95 | max |
|---|---|---|---|---|
| Seconds | 52–72 | 241–282 | ~1046 | ~1172 |

The median of about 4.6 minutes is the 300-second history-refresh cycle. The strict strategy
runs right after storage, so today each M5 decision is taken up to about 5 minutes after the
bar closes. The p95 and max include catch-up after restarts. Phase 3's target is a decision
within a few seconds of the bar close, measured rather than promised.

**Worker cadence (from the code; the plan's observations still hold).**
- `tick()` runs every `WORKER_HEARTBEAT_S` (15 s): connect, then heartbeat, then `_protect()` (trade monitor), then symbol refresh.
- `_sync_history()` runs only every `WORKER_HISTORY_REFRESH_S` (300 s): fetch the bars, then analysis, then strategy, then risk and execution.
- The supervisor runs one process per broker plus the news worker, and alerts.
- Execution needs both `TRADING_ENABLED` and `/controls/enable`. Both are on as of 14 Dec.

## Engineering notes for later phases

- **Phase 4 needs intrabar history.** The stored history is M5 and above. An early-entry
  trigger can't be backtested honestly on M5 bars, because the order of prices inside a bar is
  unknown. Before choosing triggers, download M1 bars (and, if practical, ticks via
  `copy_ticks_range`) for the backtest period. Until then, early-entry results would be
  optimistic.
- **Validation bar.** The strict strategy itself has no proven edge yet (Phase 9: every 95%
  interval includes zero, or barely clears it after testing six variants). The early strategy
  must clear the same out-of-sample gate on its own. Entering sooner is not evidence of
  profit.
- **Currency.** Both demo accounts are in ZAR, so combined monetary risk adds like with like
  today. Phase 5 must still verify that limits are expressed per account and that any
  cross-account sum fails closed when currencies differ (plan 6.1).
- **Known data issue.** RCG XAUUSD stores `tick_value = 0` (captured from a terminal that had
  just started). The backtester derives it from the USD rate of RCG's other symbols. Live
  sizing uses `order_calc_profit`; confirm on the next run that RCG gold signals size correctly.

## Session handover log

### Session record 1 — 14 December 2026

| Field | Record |
|---|---|
| Phase / task | Phase 0 — baseline and safety checks |
| Objective | Confirm the repository matches the archive; record versions and configuration; back up the DB; run the test baseline; measure current cadence and latency. |
| Files inspected | redesign plan (docx), `Automated-Trading-Systems-main.zip`, git HEAD, `.env` (masked), `.gitignore`, `README.md`, `app/api/routes.py`, `app/services/controls.py`, market_data timings in PostgreSQL |
| Files changed | `README.md` (corrected "cannot place orders yet", the `/controls/enable` row, the title and health text), `docs/REDESIGN_TRACKER.md` (new) |
| What was implemented | No code changes. Documentation and tracker only. |
| Tests/commands executed | archive-vs-HEAD hash comparison; `pip freeze`; `alembic current`; `scripts/backup_db.ps1`; `pytest -q`; `ruff check app tests`; SQL latency query |
| Test results | `pytest -q`: 287 passed, 0 failed in 219 s. `ruff check app tests`: all checks passed. Backup verified (`pg_restore -l`). |
| Issues discovered / decisions made | 1) `node_modules` committed. 2) The system and DB were shut down at about 19:32 UTC; only the DB was restarted, for the backup. 3) The README's capability statements were stale (fixed). 4) Bar-to-decision latency has a median of about 4.6 min. |
| Remaining work | Feature branch and baseline commit (needs approval); Phases 1–7. |
| Next exact action | Create the branch `redesign/phase-1-market-monitoring`, then add tick/quote retrieval with freshness to `MT5Adapter` with tests. |
| Git commit / checkpoint reference | `main` @ `2e33b6b` (baseline). Working-tree changes are not committed yet. |

### Session record 2 — 14 December 2026

| Field | Record |
|---|---|
| Phase / task | Phase 1 — market monitoring and incremental data |
| Objective | Store completed bars seconds after they close instead of on the 300 s cycle, without touching strategy, risk or protection. |
| Files inspected | `app/brokers/worker.py`, `app/brokers/mt5_adapter.py`, `app/brokers/interfaces.py`, `app/core/config.py`, `tests/fake_mt5.py`, `tests/test_worker.py`, `tests/test_execution.py` |
| Files changed | `app/brokers/interfaces.py` (`MarketTick`, protocol methods), `app/brokers/mt5_adapter.py` (`latest_tick`, `forming_bar_open`), `app/brokers/market_monitor.py` (new), `app/brokers/worker.py` (slow cycle and fast poll split), `app/core/config.py` (`MARKET_*` settings with validation), `tests/test_market_monitor.py` (new, 16 tests), `tests/test_worker.py` and `tests/test_execution.py` (advance the simulated clock between full cycles), `.env.example`, `README.md`, `docs/ARCHITECTURE.md`, this tracker |
| What was implemented | See the list below this table. |
| Tests/commands executed | `ruff check app tests`; `pytest -q` (full) |
| Test results | 303 passed, 0 failed (243 s); ruff clean |
| Issues discovered / decisions made | See the list below this table. |
| Remaining work | Live measurement (acceptance). Then Phase 2: incremental analysis. |
| Next exact action | See "Next exact action" in the checkpoint. |
| Git commit / checkpoint reference | branch `redesign/phase-1-market-monitoring`; Phase 1 commit follows `ed64567` |

What was implemented:
1. `latest_tick()` returns bid/ask, UTC tick time with ms precision, age and terminal call duration, and rejects invalid quotes.
2. The worker runs the slow cycle (heartbeat, protection first, symbols, 300 s catch-up and strategy) every 15 s as before.
3. A new fast poll runs every `MARKET_POLL_S` (1 s). It detects a completed bar from the first tick past its close, then fetches and stores only the new bars through the existing `_insert_bars` (validation and unique key).
4. A bar the terminal hasn't built yet is retried with a 1–30 s back-off. A bar the broker never formed is resolved from the forming bar.
5. Poll errors are contained and logged once per streak. A lost terminal triggers a reconnect.
6. Metrics are logged every 5 min.

Issues discovered / decisions made:
1. **Protection cadence.** The plan says to preserve `_protect()` on every worker cycle. The worker now cycles every second, so protection stays on the 15 s slow cycle (its previous cadence). It always runs first in that cycle and is never skipped by fast-poll failures; a test covers this. Running it every second would add terminal and database load without a protection benefit at today's positions. Revisit in Phase 5 if needed.
2. **Two existing tests** assumed every `tick()` was a full cycle. They now advance the simulated clock by one heartbeat between full cycles. The behaviour they verify is unchanged.
3. **Analysis and strategy timing are deliberately unchanged** (plan Phase 3). Bars now arrive early, but decisions still happen on the 300 s cycle.
4. **Tick staleness is logged, not enforced** (plan: entry gating comes later).

### Session record 3 — 15 December 2026

| Field | Record |
|---|---|
| Phase / task | Phase 1 — live acceptance |
| Objective | Measure bar close→stored on both demo terminals and check integrity and cadence. |
| Files changed | this tracker |
| Tests/commands executed | 32-minute live run of commit `49ba9c1`, 07:40–08:12 UTC; SQL over `market_data`, `account_snapshots`, `audit_events`; worker logs; both MT5 terminal journals |
| Test results | See the table below. |
| Remaining work | Phases 2–7 |
| Next exact action | See the checkpoint. |

Close→stored for bars that closed during the run (seconds):

| Timeframe | Bars | min | median | p95 | max |
|---|---|---|---|---|---|
| M5 | 42 | 0.89 | 1.27 | 207.98 | 218.75 |
| M15 | 12 | 0.89 | 1.18 | 1.35 | 1.35 |
| H1 | 6 | 0.89 | 1.02 | 1.16 | 1.16 |
| H4 (Exness) | 3 | 0.89 | 0.89 | 0.89 | 0.89 |

- The M5 p95 and max come only from the three RCG bars that closed at 07:50 during the outage below. On Exness the M5 maximum was 2.18 s.
- No duplicates, no rejected bars, no missing M5 bars on any symbol.
- Full cycle (heartbeat, then protection): median gap 15.5 s. Maximum 16.0 s on Exness and 306 s on RCG (outage). No `monitor_failed` events.
- A poll takes about 0.4 ms (p95 about 48 ms).

Issue observed, not caused by Phase 1: the RCG terminal lost its trade server from 07:48:34 to
07:53:28 UTC according to its own journal. The worker reconnected 10 s after the terminal did,
and the catch-up stored the missed bars. While a terminal is offline, the worker cannot check or
manage that broker's positions; only broker-side stops protect them. None were open. The same
error occurred on 14 Dec at 12:40 UTC, before this change.

Limits of this evidence: one quiet 32-minute window on a Tuesday morning. It does not cover the
US open, the D1 rollover or a weekend reopening.

### Session record 4 — 15 December 2026

| Field | Record |
|---|---|
| Phase / task | Phase 2 — incremental analysis |
| Objective | Recompute only timeframes whose bars changed, with results identical to the full analysis. |
| Files changed | `app/analysis/cache.py` (new), `app/analysis/engine.py`, `app/analysis/service.py`, `app/strategies/service.py`, `app/brokers/worker.py`, `app/core/config.py`, `.env.example`, `tests/test_analysis_cache.py` (new, 11 tests) |
| Tests/commands executed | `pytest -q` (full); `ruff check app tests`; cached-vs-full replay of stored bars into a scratch SQLite database |
| Test results | 314 passed, 0 failed. Replay: 0 differences in 3,600 steps. |
| Remaining work | Phases 3–7 |

Finding: stored analysis was already incremental. The repeated work was in
`strategies/service.evaluate`, which reloaded and re-analysed all five timeframes on every
evaluation (about 425 ms per symbol on the live database, mostly loading).

What was implemented:
1. `AnalysisCache` keeps each symbol/timeframe's frame and analysis. Every use first reads a fingerprint of the stored window (first and last open time, count, max and sum of row ids) and compares it with the engine version and parameters, server offset and DST rule. Any difference recomputes.
2. The worker shares one cache between analysis storage and the strategy. The API and any caller without a cache still use the full path.
3. Non-default engine parameters are now part of `analyzer_version` (`ta-1.0+<hash>`). Before, a parameter change left old stored analyses counted as current until the next bar. Default parameters keep `ta-1.0`.
4. `ANALYSIS_CACHE=false` restores full recomputation.

Replay evidence (300 M5 steps per symbol in each window; decision, all five analyses and all
five frames compared at each step):

| Window | Steps | Differences | Full | Cached |
|---|---|---|---|---|
| 14–15 Dec | 1,800 | 0 | 300 ms | 108 ms |
| 30 Oct–3 Nov (US clock change and a weekend) | 1,800 | 0 | 299 ms | 107 ms |

Known limit: editing bar prices directly in SQL does not change the fingerprint. Restart the
worker after doing that. The application itself only inserts or deletes bars.

### Session record 5 — 15 December 2026

| Field | Record |
|---|---|
| Phase / task | Phase 3 — strict strategy on the faster pipeline |
| Objective | Evaluate the unchanged strict strategy as soon as an M5 bar closes. |
| Files changed | `app/brokers/worker.py`, `app/brokers/market_monitor.py`, `app/market_data/service.py` (`bar_missing`), `app/core/config.py`, `.env.example`, `tests/test_bar_close_strategy.py` (new). No change to `app/strategies`, `app/risk`, `app/execution` or `app/backtest`. |
| Tests/commands executed | `pytest -q` (full); `ruff check app tests`; old and new worker run over stored bars through a simulated terminal |
| Test results | 338 passed, 0 failed. Comparison below. |
| Remaining work | Live switch (operator decision) and live measurement of close→decision. Phases 4–7. |

What was implemented:
1. After each fast poll, any symbol whose newest stored M5 bar has not been evaluated is analysed and evaluated. The 300 s cycle remains as fallback. Each bar is evaluated once.
2. The evaluation waits until the M5 bar is complete and every weekday bar of the other timeframes that closed with it is stored (`bar_missing`, counted in broker server time). After 2 minutes it goes ahead, and the strategy's own freshness check refuses to trade (`stale_data`).
3. An evaluation that raises is retried by the 300 s cycle only, not every second.
4. M5 close→decision time is in the `market:` log line.
5. `STRATEGY_ON_BAR_CLOSE=false` restores the previous timing.

Comparison (`BrokerWorker` old and new settings, same stored bars, HTF bars delivered 3–5 s late):

| Broker | Period | Decisions | Different | Signals old / new / same |
|---|---|---|---|---|
| Exness | 13–15 Dec | 1,121 | 2 | 55 / 55 / 55 |
| Exness | 1–3 Nov | 942 | 3 | 34 / 34 / 34 |
| RCG | 13–15 Dec | 1,163 | 2 | 64 / 64 / 64 |
| RCG | 1–3 Nov | 941 | 2 | 16 / 16 / 16 |

All 9 differences are the 21:55 UTC bar before the daily break: ticks stop, the H1 bar is not
fetched within 2 minutes, and the new worker answers `stale_data`. Neither worker signalled there.

Found and fixed during verification: the first version counted due bars with `is_fresh()`, which
steps in UTC and is an hour out across a DST change. It missed RCG's first H4 bar on 2 Nov 2026.

Open finding, not changed: `is_fresh()` itself still has that error, and the strict strategy uses
it. It matters for RCG on the Monday after a US clock change (next: 15 Mar 2027) if an H4 or D1
bar is also late. Fixing it could only refuse trades, but it changes strict behaviour, so it
needs operator approval (plan 4.1).

Limit of this evidence: the close→decision time here is simulated. It must be measured live.

### Fix — bars cut off after a terminal restart (15 December 2026)

Found by comparing downloaded history with the live database. A terminal that has just opened
first shows its saved copy of the newest bars, cut off where it stopped. The worker stored those
as completed and never corrected them. This predates the redesign. In the live database it left
9 wrong bars on RCG NAS100 and Exness US30m/USTECm (among them RCG NAS100 D1 of 14 Dec: close
26,165 instead of 26,074) and 60 missing bars on USTECm.

1. Every catch-up compares the overlapping bars with the terminal, replaces differing ones (delete and insert, so cached analysis is invalidated) and adds missing ones. The first catch-up after connecting checks the newest 600 per timeframe. Each correction is audited (`bars_corrected`).
2. For `WORKER_SETTLE_S` (120 s) after connecting, bars are re-checked every slow cycle and nothing is analysed or decided. Heartbeat and trade protection run as usual.
3. Rehearsed on a copy of the live data: all wrong and missing bars in the window were repaired.

### Live acceptance of Phase 3 — 15 December 2026

Commit `371b595` (Phase 3 plus the truncated-bar fix), both demo accounts, 10:35–11:08 UTC.

| Check | Result |
|---|---|
| M5 close→stored | 36 bars: median 2.58 s, max 4.21 s |
| M5 close→decision | median 3.6 s (Exness), 3.7 s (RCG) |
| Evaluations | 7 closes × 3 symbols per broker, once each |
| 11:00 hourly close | all six H1 bars stored at 11:00:02.5–02.6, decisions after them |
| Full cycle (heartbeat, then protection) | median 15.5 s, max 15.9 s |
| Duplicate or missing bars, duplicate signals, errors | none |
| Full test suite on this commit | 344 passed |

The forward test on the new timing starts at 10:34:49 UTC on 15 Dec 2026, the end of the first
settling period. No trades had been placed before it.

Clock: Windows reports the PC clock as not synchronised. The age of the newest quote rose from
about 0.7 s to about 2 s on both brokers between 07:40 and 11:08 UTC, which fits the PC running
ahead by a further 0.4 s per hour. The delays above therefore include roughly 1–2 s of clock
error. Synchronise the clock before relying on any check measured in seconds, such as the
early-entry quote age limit.

Limits: 33 minutes on one morning. No signal passed the target check, so no order was placed
through the new timing. The US open, the daily rollover and a weekend reopening are not covered.

### Session record 6 — 15 December 2026

| Field | Record |
|---|---|
| Phase / task | Phase 4 — check available M1/tick history |
| Result | Stopped before any result. No data downloaded. |
| Next exact action | With the workers stopped and the terminals open, repeat the history check and download. |

Incident: the history check asked the running Exness terminal for old M1 bars and ticks. The
terminal blocked, so the live Exness worker had no heartbeat and no trade protection from
09:44:58 to about 09:50:50 UTC. No trades were open. The "silent" alert fired. The worker
recovered once the check was stopped and stored the bars it had missed. RCG was not affected.

Rule from now on: no history or tick requests to a terminal while its worker is running.
Consider for Phase 5: the worker has no time limit on a blocked terminal call.

### Session record 7 — 15 December 2026

| Field | Record |
|---|---|
| Phase / task | Phase 4 — intrabar history |
| Result | All timeframes downloaded with the workers stopped, after the operator set "Max bars in chart" to Unlimited. Saved as raw server-time arrays in `data/research/bars/` (git-ignored, 640 MB with the first partial download). |
| Next exact action | See the checkpoint. |

| Symbols | M1 from | M1 bars | Gaps over 5 days |
|---|---|---|---|
| RCG XAUUSD, US30, NAS100 | 4 Sep 2023 | about 1.15 million each | none |
| Exness XAUUSDm | 16 Sep 2022 (request limit reached; may go back further) | 1.5 million | none |
| Exness US30m, USTECm | 26 Jun 2023 | about 0.88 million each | 30 Jun 2023–31 Mar 2024 and 17 Jul–11 Oct 2026 |

Tick history is slow and failed for May 2026 on Exness, so backtests use M1 bars.

### Retest of the strict strategy on three years — rules fixed before the run (15 December 2026)

Purpose: an honest baseline for Phase 4. Written before any result was seen.

- Data: the bars downloaded on 15 Dec 2026. Compared with the live database, prices match on all but a handful of bars.
- Variants: `baseline` (live rules), `wider_stops`, `zone_rejection_only`, `bos_retest_only`. The last three stood out in the one-year backtests, so that year (7 Dec 2025 onwards) is **not** evidence for them.
- **Unseen period: everything before 7 Dec 2025.** It decides. The last year is shown separately.
- Costs: recorded spread per bar, half a spread entry slippage, one spread stop slippage, today's swap rates and USD/ZAR rate. Commission 0, as configured.
- Measure: mean R per trade with a 95% bootstrap interval. "Evidence of an edge" means the interval is above 0 in the unseen period **and** the mean is positive in the last year **and** RCG and Exness do not contradict each other.
- RCG is the main account for US30 and NAS100. Exness is missing Jul 2023–Mar 2024 and Jul–Oct 2026 for them. The brokers quote the same markets, so agreement between them is a consistency check, not twice the evidence.
- Position-size limits: results are shown with the real minimum volumes and, separately, without them, because RCG's 0.1-lot index minimum blocks many trades.
- No variant is added or changed after seeing the results.

### Retest of the strict strategy — results (15 December 2026)

**By the rules above, no version shows evidence of an edge.** Every unseen-period interval includes 0 on both brokers. This does not prove there is no edge: the intervals are wide.

Each cell: mean R per trade (95% interval), number of trades. Unseen is RCG Dec 2023–Dec 2025, Exness gold Jun 2021–Dec 2025, Exness indices mid-2024–Dec 2025.

Without broker minimum volumes:

| Version | RCG unseen | Exness unseen | RCG last year | Exness last year |
|---|---|---|---|---|
| `baseline` | -0.056 (-0.27 to +0.17), 211 | +0.025 (-0.19 to +0.25), 229 | +0.245 (-0.17 to +0.69), 68 | -0.157 (-0.49 to +0.20), 81 |
| `wider_stops` | +0.143 (-0.11 to +0.39), 183 | +0.055 (-0.18 to +0.30), 193 | +0.260 (-0.20 to +0.71), 61 | +0.041 (-0.36 to +0.47), 67 |
| `zone_rejection_only` | +0.066 (-0.18 to +0.32), 187 | +0.003 (-0.23 to +0.23), 202 | +0.544 (+0.06 to +1.05), 58 | +0.006 (-0.40 to +0.44), 62 |
| `bos_retest_only` | +0.163 (-0.12 to +0.45), 146 | +0.102 (-0.16 to +0.37), 160 | +0.126 (-0.31 to +0.57), 60 | +0.020 (-0.37 to +0.44), 66 |

With the real minimum volumes and balances:

| Version | RCG unseen | Exness unseen | RCG last year | Exness last year |
|---|---|---|---|---|
| `baseline` | -0.093 (-0.31 to +0.12), 204 | +0.034 (-0.18 to +0.26), 231 | +0.340 (-0.11 to +0.79), 59 | -0.111 (-0.44 to +0.25), 81 |
| `wider_stops` | +0.130 (-0.12 to +0.39), 171 | +0.068 (-0.17 to +0.31), 194 | +0.543 (+0.04 to +1.11), 47 | +0.097 (-0.31 to +0.54), 67 |
| `zone_rejection_only` | +0.034 (-0.21 to +0.29), 176 | +0.005 (-0.21 to +0.24), 205 | +0.638 (+0.09 to +1.18), 49 | +0.020 (-0.40 to +0.44), 65 |
| `bos_retest_only` | +0.108 (-0.17 to +0.39), 137 | +0.110 (-0.15 to +0.39), 159 | +0.081 (-0.41 to +0.58), 45 | -0.025 (-0.42 to +0.39), 65 |

- The live rules (`baseline`) averaged about zero: slightly negative on RCG, slightly positive on Exness. Largest fall in simulated equity in the unseen period: 35% RCG, 26% Exness without minimum volumes. The simulator does not apply the 10% maximum-drawdown stop, which live trading would have hit.
- On RCG, `zone_rejection_only` (and `wider_stops` with real minimum volumes) has an interval above 0 in the last year only. That is the year they were picked from; it did not repeat in the unseen period or on Exness.
- US30 was negative for the live rules in both periods on both brokers. This is an observation, not a tested rule; dropping US30 because of it would need new unseen data.
- Check: the RCG last-year figures reproduce the Phase 9 report exactly for all four versions. The Exness ones differ because Phase 9 had no Exness index history before October 2026; every trade that appears in both runs is identical.
- Data fault found: Exness recorded a spread of 0 for gold until late November 2022, so those trades cost too little. Re-run with 0.20 (the 2023 median) on those bars, the unseen Exness baseline goes from +0.025 to -0.006 and no conclusion changes. This check was added after seeing the results.
- Not modelled: news blackouts, quote age, historical swap and exchange rates.
- Scripts and raw results are in `data/research/` (git-ignored).

### Session record 8 — early-entry result (15 December 2026)

**`early_entry` early-1.0 failed its pass mark and stays off.** It is not connected to the worker. Full figures: `docs/EARLY_ENTRY_PLAN.md`.

- Chosen on 2024 (`momentum_ema`), tested once on Jan 2025–Dec 2026: 206 trades, mean +0.081R (95% interval -0.14 to +0.32). The strict strategy on the same bars and costs: +0.225R (-0.02 to +0.47).
- Second check, Exness gold Oct 2022–Nov 2023: -0.505R over 27 trades.
- Entering earlier did not improve the setups both strategies traded: -0.151R per trade (-0.41 to +0.10), 84 pairs.
- The strict figure here is higher than in the three-year retest because this comparison applies no account limits (loss lockout, correlated risk). On the 2025 trades both simulators took, they agree: +0.133R and +0.139R. It does not change the retest's conclusion.

### Session record 9 — Phase 5 built (15 December 2026)

Faults found by review in the code that is live today. None has caused harm: no strategy trade has ever been placed.

| # | Fault | Now |
|---|---|---|
| 1 | A crash while sending left the trade PENDING, which nothing watched; a filled order could stay open with its stop unchecked | SUBMITTED is saved before sending; the monitor covers both states |
| 2 | Risk of an unclear order was released after 5 min by the other broker's worker if its own was offline | The reservation is linked to the trade at once |
| 3 | The risk lock was held during terminal calls, so one frozen terminal could block the other broker's worker, trade protection included | Terminal calls come first; the wait is limited |
| 4 | A failed or briefly empty position list was read as "closed": the trade was written off and its stop no longer checked | A closing deal is required |
| 5 | "No answer" with no error code, and unknown codes, counted as a refusal | Only known refusal codes do |
| 6 | Trade times were broker time labelled UTC (RCG 2–3 h off), which moves the daily loss lockout | Converted |
| 7 | One failing trade, or one failed close during close-all, stopped the rest | Each is handled separately |
| 8 | Accounts with unknown or old balances were left out of, or trusted in, the combined limits | New trades are blocked |

Plan checklist: arbitration and deduplication; simultaneous reservations (10 rounds of 12 racing orders, 0 breaches; with the lock removed the same race does break the limits); currency and combined risk; bounded reconciliation; stop protection and recovery. All covered by `tests/test_execution_safety.py`, `test_portfolio_risk.py`, `test_postgres_concurrency.py`, `test_watchdog.py`.

Strict strategy rules are unchanged. With one strategy running, arbitration changes nothing.

**Checked on the real terminals, workers stopped, sending disabled:** `order_trace` finds the past smoke-test orders on both brokers by ticket, by comment and from order history alone; an unknown ticket returns an empty result, not an error; a loss of 10.0 per lot converts at about 17.6 ZAR per USD on every symbol, matching the live USD/ZAR quote; RCG gold sizes correctly (its tick value is now reported). No currency conversion was added: both accounts are in ZAR.

Consequence for the operator: if one broker's worker stops, the other stops opening trades after 5 minutes (plan 6.1: a stale account snapshot must block).

**Live acceptance, 15 December 2026, 17:13–17:44 UTC**, both demo accounts. A first attempt at 15:35 ended after 8 minutes when the operator closed the programs.

| Check | Result |
|---|---|
| M5 close→stored | 36 bars: median 1.22 s, max 3.07 s; none missing or duplicated |
| M5 close→decision | median 2.2 s (Exness), 2.4 s (RCG) |
| Heartbeat (and trade protection) | median 15.6 s, max 16.8 s |
| Liveness | longest quiet spell 1.5 s; no false restart |
| Errors, warnings, critical events | none |
| Setup identity | stored on new signals |

Limits: one quiet evening half-hour with no confirmed signal, so no order, arbitration or reconciliation ran live. Hourly closes, the US open and a frozen terminal were not covered live.

### Session record 10 — Phase 6 built (15 December 2026)

| Plan item | Result |
|---|---|
| Strategy comparison and live opportunity diagnostics | Strategies page (signals, trades, win rate, R, profit factor, drawdown, slippage, refusal reasons per strategy); Live status page |
| Stage-by-stage latency telemetry | Bar stored, decision and each order step: median, 95%, 99%; app time and broker time apart |
| Audited strategy controls and version visibility | Switch per strategy, reason required to switch off; rules, settings, limits, schema and analysis versions shown |
| Emergency stop, disable and close-all remain functional | Tested through the API, also with the strategy switched off; a strategy switch never overrides them |

- `strategy_settings.is_active` is false in the live database and was never read. Using it as the switch would have stopped trading on installation, so the switch is a new table that starts on for strict entry.
- `early_entry` cannot be enabled from the dashboard or by editing the database row.
- Pages checked in a browser on simulated data, and the endpoints on a copy of the live database (71 signals, all rejected: 64 too little room to the target, 7 stop too wide).
- Order speed, slippage and results are empty until the first trade.
- Prepared setups are shown as the current state per market; their history is not stored.

**Live acceptance, 15 December 2026, 18:22–18:43 UTC.** The page code was run read-only against the live database once a minute for 20 minutes and compared with the raw tables for all six markets.

| Check | Result |
|---|---|
| Last bar, decision and reason on the page against bars and audit log | 120 comparisons, 0 differences |
| Price age shown | median 8.7 s, max 16.4 s (saved every 15 s) |
| M5 close→decision | median 2.7 s |
| Heartbeat | median 15.7 s, max 16.0 s |
| Errors, warnings, missing status writes | none |
| Access without login | refused (401) |

- Found: the first decision after a start includes the 2-minute settling time and was counted as decision speed. Fixed on `redesign/phase-7-validation`; goes live with the next installation. Display only.
- The earlier Phase 5 gap on hourly closes is covered: the 18:00 UTC H1/H4 close was stored within 2.8 s with no errors.
- Not covered live: an order, and therefore order speed, slippage and per-strategy results. The emergency stop, disable and close-all were tested on the simulated broker, not pressed on the live system.

### Session record 11 — Phase 7 preparation (16 December 2026)

Done on `redesign/phase-7-validation`, with the bot and its database off. **Not installed on the live system.**

| Plan item | State |
|---|---|
| Full regression suite and migration tests | Passed on this PC; repeat on the new computer |
| Historical backtests with out-of-sample evaluation and costs | Done (three-year retest, session of 15 Dec): no evidence of an edge |
| Disconnects, stale feeds, gaps, news, spread spikes, unclear answers | 19 drills through both brokers' complete workers, simulated terminals: pass. Four to repeat by hand in stage 2 |
| RCG and Exness alone, then together | Rules written; needs weeks of running |
| Review of drawdown, expectancy, slippage, missed signals, latency, limits | Tools ready: forward report, dashboard |
| Explicit human approval before live | Written into the plan; live stays blocked |

Found and fixed:

1. **Order filled beyond its stop.** The emergency close was skipped when the broker already showed the stop. Now it is always closed.
2. **No spread limit existed.** A SELL enters at the bid, so its live R:R looks normal in a spread spike. New default: refuse above 3 x the symbol's usual spread (median of the newest 500 M5 bars), `RISK_MAX_SPREAD_MULT`. None of last year's 517 signals came at more than 2 x the usual spread, so past results don't change.
3. **Readiness could pass a strategy without an edge.** New `edge` check; it fails for strict entry.
4. The forward test now has a start mark, measures running time (95% of market hours required) and lists operator actions.
5. The forward report and backtest read the newest settings row of any strategy; now only strict entry's.

### Session record 12 — move scripts (16 December 2026)

`scripts/prepare_move.ps1`, `scripts/setup_pc.ps1`, `app/ops/move.py`, `docs/MOVING.md`.

- Rehearsed end to end with two throwaway copies: cancel, refuse a wrong folder, pack, retire, refuse to start, refuse a damaged package, fresh install of every Python package, restore, run again, undo.
- **Not rehearsed for real:** Docker and PostgreSQL were replaced by a stand-in because Docker was off, so the real `pg_restore`, the trade-number step and the program installation with winget run for the first time during the move. The old computer stays intact, so a failure there costs only time.
- Found: `start_trading.ps1` and `backup_db.ps1` stopped with an error when Docker was closed. Fixed.
- Found: the container name followed the folder name, and GitHub's copy has a different one. Fixed.
- Found: Python package versions were not pinned. Added `requirements.lock.txt`.
