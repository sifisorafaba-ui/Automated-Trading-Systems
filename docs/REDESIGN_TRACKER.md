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
| 0 — Baseline | **COMPLETE** (14 Dec 2026), except the feature branch | Repository = ZIP (1,144 files identical). Versions and configuration recorded. DB backup `backups/trading-20261214-194954.dump`. Test baseline recorded. Latency measured. README corrected. A feature branch needs operator approval (see blockers). |
| 1 — Market monitoring | NOT STARTED | |
| 2 — Incremental analysis | NOT STARTED | |
| 3 — Strict strategy integration | NOT STARTED | |
| 4 — Early-entry strategy | NOT STARTED | |
| 5 — Arbitration/risk/execution | NOT STARTED | |
| 6 — Dashboard/metrics | NOT STARTED | |
| 7 — Demo validation/release | NOT STARTED | |

## Current checkpoint

| Field | Value |
|---|---|
| Current phase | Phase 1 — Market monitoring and incremental data (not started) |
| Current task | Create the feature branch `redesign/phase-1-market-monitoring` from `main` @ `2e33b6b`. |
| Last completed task | Phase 0 baseline (see session record 1). |
| Last test run | 14 Dec 2026, full suite (`pytest -q`) and `ruff check app tests` |
| Test result | 287 passed, 0 failed (219 s); ruff: all checks passed |
| Current branch / commit | `main` @ `2e33b6b` ("Project completion", 14 Dec 2026 21:13 SAST; includes all Phase 1–10 work), plus this session's uncommitted README/tracker edits |
| Files changed in latest session | `README.md` (stale capability statements corrected), `docs/REDESIGN_TRACKER.md` (new) |
| Known blockers | (1) Operator approval to create the branch and commit the current working tree as the baseline. (2) The trading system was shut down at about 19:32 UTC on 14 Dec; restart it with the terminals open before any live measurement. |
| Next exact action | Branch from `main`, then add tick/quote retrieval with freshness metadata to `MT5Adapter` (Phase 1, first checkbox), with tests in `tests/test_mt5_adapter.py`. |
| Last updated | 14 December 2026 |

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
