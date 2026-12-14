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
| 1 — Market monitoring | **CODE COMPLETE, live measurement pending** | Tick retrieval with UTC time, age and call duration; tick-driven completed-bar sync; slow cycle and protection unchanged; metrics logged; kill switch `MARKET_FAST_SYNC`. 303 tests pass (16 new). Acceptance still needs a live run on both demo terminals showing bar close→stored in seconds (see checkpoint). |
| 2 — Incremental analysis | NOT STARTED | |
| 3 — Strict strategy integration | NOT STARTED | |
| 4 — Early-entry strategy | NOT STARTED | |
| 5 — Arbitration/risk/execution | NOT STARTED | |
| 6 — Dashboard/metrics | NOT STARTED | |
| 7 — Demo validation/release | NOT STARTED | |

## Current checkpoint

| Field | Value |
|---|---|
| Current phase | Phase 1 — Market monitoring and incremental data |
| Current task | Live measurement on both demo terminals (acceptance for Phase 1). |
| Last completed task | Phase 1 code and tests (session record 2). |
| Last test run | 14 Dec 2026, full suite (`pytest -q`) and `ruff check app tests` |
| Test result | 303 passed, 0 failed (243 s); ruff: all checks passed |
| Current branch / commit | `redesign/phase-1-market-monitoring` (from `main` @ `2e33b6b`); Phase 0 commit `ed64567`; Phase 1 commit recorded in session record 2 |
| Files changed in latest session | see session record 2 |
| Known blockers | The trading system is shut down (since about 19:32 UTC on 14 Dec). The live measurement needs both MT5 terminals open and `scripts\start_trading.ps1` run from this branch. |
| Next exact action | With the system running for at least 30 minutes, read the `market:` lines in `logs/worker-*.log` and rerun the Phase 0 latency query. Target: M5 close→stored median under 5 s (was about 280 s), no duplicate or rejected bars, protection still every 15 s. Then mark Phase 1 complete and start Phase 2 (incremental analysis). |
| Last updated | 14 December 2026 (session 2) |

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
