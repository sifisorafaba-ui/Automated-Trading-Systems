# Automated Trading System — demo trading, validation phase (Phases 1–10 built)

## Starting everything and the dashboard

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start_trading.ps1
```

Starts Docker and the database, checks both MT5 terminals are open, starts the workers and the
API in their own minimized windows ("Trading workers", "Trading API") and opens the dashboard
at http://127.0.0.1:8000/dashboard/. Those windows keep running when an editor or terminal tab
closes; close a window (or press Ctrl+C in it) to stop that part.

**Login.** Create your user once (the password is typed at a hidden prompt, min 10 characters):

```powershell
python -m app.auth.users add yourname --role operator
```

`operator` may change controls, limits and switches; `viewer` can only look. Every change is
in the audit log under the username. Sessions last 12 hours. The API must stay on 127.0.0.1.

**Dashboard pages:** Overview (accounts, portfolio, market, news), Signals (with the reasoning
and every risk check), Trades & performance (open positions live, history, win rate, R, equity
curve), Chart (candles, EMAs, zones and levels per timeframe), Controls & risk, System (worker
health, data freshness, errors, audit log). To change the dashboard: `cd dashboard`,
`npm install`, `npm run dev` (port 5173, proxies the API), then `npm run build`.

## Turning on automated demo trading

Nothing trades until every switch below is on. Do them in order, demo accounts only:

1. Run the smoke test on each broker and check it ends with the stop VERIFIED and the
   position closed:
   ```powershell
   python -m app.execution.smoke --broker EXNESS --instrument XAUUSD --yes
   ```
2. Review and approve the risk limits: `GET /risk/status`, then
   `POST /risk/limits/{id}/approve`.
3. Enable the brokers and instruments you want: `PUT /accounts/{id}/trading` and
   `PUT /accounts/{id}/symbols/{XAUUSD|US30|NAS100}/trading` with `{"enabled": true}`.
4. Set `TRADING_ENABLED=true` in `.env` and restart the supervisor (first key).
5. `POST /controls/enable` (second key).

To stop: `POST /controls/disable` (no new trades), `POST /controls/emergency-stop`
(blocks entries; open positions stay protected and monitored) or `POST /controls/close-all`
(emergency stop + close every position of this system at both brokers).

Multi-timeframe trading system for XAUUSD, US30 and NAS100 through MT5 (RCG Markets, Exness).
**The system places orders on the demo accounts** when automated trading is enabled: broker
workers read account data, symbols and price history, validate every bar, analyse each new bar,
evaluate the `mtf_price_action` strategy on each new M5 bar, pass signals through the risk
engine and send orders with a broker-verified stop-loss. Two keys must both be on:
`TRADING_ENABLED=true` in `.env` and `POST /controls/enable` (operator). Live (real-money)
trading is blocked (`LIVE_TRADING_ALLOWED=false`, `ALLOW_LIVE_ACCOUNT_CONNECTION=false`).
**The strategy is not validated:** the Phase 9 backtest shows no proven edge yet; see the
backtest and forward-test reports (Phase 10) before relying on any signal.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for components, data flow and the schema.

## Setup (Windows 11, PowerShell)

Keep the project at a short path such as `C:\dev\Automated-Trading-System`: very long paths
stop Windows from loading the compiled parts of SQLAlchemy/pydantic.

```powershell
py -3.12 -m venv .venv          # 3.12 or 3.13
.\.venv\Scripts\Activate.ps1    # if blocked: Set-ExecutionPolicy -Scope Process Bypass
python -m pip install --upgrade pip
pip install -r requirements.txt
Copy-Item .env.example .env     # review values; change the DB password for any shared use
docker compose up -d db         # PostgreSQL on 127.0.0.1:5433 (POSTGRES_HOST_PORT)
alembic upgrade head            # create/upgrade tables
python -m app.db.seed           # brokers, instruments, default limits, controls row
uvicorn app.main:app --host 127.0.0.1 --reload
```

* API docs: http://127.0.0.1:8000/docs
* Health: http://127.0.0.1:8000/health → `status: healthy` and the trading switches

## MT5 terminals (Phase 2)

1. Install **two separate MT5 terminals**, one from each broker's website, into separate
   folders, e.g. `C:\MT5\RCG` and `C:\MT5\Exness`. Two workers must never share a terminal.
2. Open each terminal and log in to a **demo** account (File → Login to Trade Account).
   Tick "Save password" so the terminal can reconnect by itself. Credentials stay in the
   terminal; this application never stores them.
3. In each terminal check Tools → Options → Charts → *Max bars in chart* is at least 100000
   (the first sync requests up to 10,000 M5 bars). To place orders, turn on the
   **Algo Trading** toolbar button and, in Tools → Options → Expert Advisors, tick *Allow
   algorithmic trading* and untick *Disable algorithmic trading when the account / profile
   has been changed*. With it off, orders fail with retcode 10027; the risk engine and smoke
   test now detect that up front.
4. Set the paths in `.env`:
   ```
   RCG_MT5_TERMINAL_PATH=C:\MT5\RCG\terminal64.exe
   EXNESS_MT5_TERMINAL_PATH=C:\MT5\Exness\terminal64.exe
   ```
   The workers never start a terminal themselves (`MT5_AUTO_LAUNCH=false`): open both
   terminals first. While one is closed its account shows `disconnected` ("MT5 terminal is
   not open") and the worker checks again every minute. Broker-side stop-losses stay in force
   while a terminal is closed, but the monitor cannot re-check stops, trail or record closes
   until it is open again.
5. Test each broker once, then run both continuously:
   ```powershell
   python -m app.brokers.worker --broker RCG --once
   python -m app.brokers.worker --broker EXNESS --once
   python -m app.brokers.supervisor          # both workers, auto-restart; Ctrl+C to stop
   ```
6. Check `GET /accounts` and `GET /accounts/{id}/symbols`. Logs: `logs\worker-rcg.log`,
   `logs\worker-exness.log`, `logs\supervisor.log`.

What a worker does:

* **Every 15 s (full cycle):** reconnect if needed → refuse a **real-money** login
  (`ALLOW_LIVE_ACCOUNT_CONNECTION=false`) or a terminal logged in to the **wrong broker** →
  record balance/equity → trade protection → discover/refresh symbols and contract specs
  (hourly, or right after you change a mapping) → every 5 minutes, a full catch-up of
  **completed** D1/H4/H1/M15/M5 bars plus analysis and strategy.
* **Every second (fast poll, `MARKET_FAST_SYNC`):** read each symbol's latest tick and store a
  newly completed bar a few seconds after it closes, converted from broker server time to
  UTC. A failure here never skips the full cycle or trade protection. `logs\worker-*.log`
  shows a `market:` line every 5 minutes with poll time, tick age and bar close→stored
  delay. Analysis and the strategy still run on the 5-minute cycle (redesign Phase 3 moves
  them).

If discovery picks the wrong symbol, or finds none, pin it:

```powershell
Invoke-RestMethod -Method Put http://127.0.0.1:8000/accounts/1/symbols/US30 `
  -ContentType application/json -Body '{"symbol": "US30.cash"}'
```

`DELETE /accounts/1/symbols/US30` returns it to automatic discovery.

## Tests

```powershell
pytest          # temporary SQLite DB + simulated MT5; no Docker or terminals needed
ruff check app tests
```

## Endpoints

| Method | Path | Effect |
|---|---|---|
| GET | `/health` | DB connectivity + trading state |
| GET | `/controls` | global switches |
| POST | `/controls/enable` | turn automated trading on (409 unless `TRADING_ENABLED=true`, no emergency stop, demo mode) |
| POST | `/controls/disable` | turn automated trading off |
| POST | `/controls/emergency-stop` `{"reason": "..."}` | block new entries immediately |
| POST | `/controls/emergency-stop/reset` | clear stop (and any close-all); trading stays off |
| POST | `/controls/close-all` `{"reason": "..."}` | emergency stop + close every position of this system |
| PUT | `/accounts/{id}/trading` `{"enabled": true}` | per-broker trading switch |
| PUT | `/accounts/{id}/symbols/{instrument}/trading` | per-instrument trading switch |
| POST | `/controls/mode` `{"mode": "demo"\|"live"}` | live refused unless allowed in `.env` |
| GET | `/accounts` | accounts, connection status, balance/equity, server time offset |
| GET | `/accounts/{id}/symbols` | symbol mapping + contract spec per instrument |
| PUT | `/accounts/{id}/symbols/{XAUUSD\|US30\|NAS100}` `{"symbol": "..."}` | pin a symbol |
| DELETE | `/accounts/{id}/symbols/{instrument}` | back to automatic discovery |
| GET | `/market/sessions` | trading sessions open now |
| GET | `/market/{account}/{instrument}/analysis` | latest analysis per timeframe |
| GET | `/market/{account}/{instrument}/candles?timeframe=H1&limit=300` | stored bars |
| GET | `/market/{account}/{instrument}/quality?timeframe=H1` | gaps, bad bars, spikes |
| GET | `/strategy/{account}/{instrument}/evaluate` | live decision with its reasons; stores nothing |
| GET | `/signals?account_id=3&status=confirmed` | stored signals, newest first |
| GET | `/signals/{id}` | one signal with its decision inputs and linked analyses |
| GET | `/news/upcoming?hours=48&impact=high` | calendar events (UTC and local time) |
| GET | `/news/status` | blackout state and next high-impact event per instrument |
| POST | `/news/events` | add/update events by hand (times with UTC offset) |
| GET | `/risk/status` | limits, equity, daily loss, drawdown, open risk, lockout |
| GET | `/risk/decisions?signal_id=` | each signal's risk decision, size and all 15 gate results |
| PUT | `/risk/limits` | new version of the risk limits (starts unapproved) |
| POST | `/risk/limits/{id}/approve` | operator approval of the active limits |

## Economic calendar and news blackouts

High-impact events block new entries on the instruments they affect (any USD event: gold, US30
and NAS100) from 30 minutes before to 30 minutes after — 45 after for jobs and inflation data,
60 after for rate decisions and central-bank events. Open positions stay protected.

Events come from the **official US release schedules** (`NEWS_PROVIDER=official`): the
iCalendar feeds and release pages of the Bureau of Labor Statistics and the Bureau of Economic
Analysis, the Census Bureau's indicator calendar and the Federal Reserve's FOMC calendar. These
are public-domain schedules published for subscription (no licence needed, no third-party
scraping; Investing.com is not used). The supervisor's news worker refreshes them every 15
minutes, but each agency is downloaded at most every 6 hours. If a download fails, the cached
copy is used for up to 7 days.

| Blocks entries (high) | Shown only (medium) |
|---|---|
| Non-Farm Payrolls, CPI, PPI, PCE, GDP (all estimates), Retail Sales, FOMC statement, press conference and minutes | JOLTS, Employment Cost Index, import/export prices, productivity, trade balance, durable goods, housing starts, new home sales |

Not covered (no official schedule): ISM PMIs, consumer sentiment, ADP, weekly jobless claims and
speeches. Add any of them with a CSV and `NEWS_PROVIDER=official,csv`
(`NEWS_CSV_PATH=...`), or load a one-off file:

```powershell
python -m app.news.service                          # refresh from the configured provider now
python -m app.news.importer C:\path\to\calendar.csv
```

Column format: `app/news/providers/csv_file.py`; template: `config/economic_calendar_template.csv`.

## Validation and operations (Phase 10)

```powershell
python -m app.validation.forward --account 3     # demo forward test vs backtest, with parity replay
python -m app.validation.readiness                # go-live checklist (spec 13.1 + ops + security)
powershell -ExecutionPolicy Bypass -File scripts\backup_db.ps1
```

See [docs/OPERATIONS.md](docs/OPERATIONS.md) for the runbook (emergency stop, recovery, alerts,
backups, VPS). The dashboard's **Validation** page shows the checklist and both forward tests.
Passing the checklist never enables live trading.

## Backtesting (Phase 9)

```powershell
python -m app.backtest.history --broker EXNESS --months 12   # download older history (terminal open)
python -m app.backtest.run --account 3                        # backtest + validation report
python -m app.backtest.run --account 3 --commission 7 --variants baseline,wider_stops
```

The report (`reports/backtest-acc<id>-<time>/summary.md`) compares strategy variants, picks one
on the first 70% of the period only, and judges it on the remaining 30% it never saw, with a
95% confidence interval on expectancy. Treat a positive in-sample result as nothing until the
out-of-sample interval is above zero. Commission defaults to `commission_per_lot` in the
broker's `adapter_config` (0 if unset): set it for accounts that charge commission.

## Analysis and maintenance commands

```powershell
python -m app.analysis.service                     # analyse all stored data now
python -m app.strategies.replay --account 3 --instrument NAS100 --days 10   # rough replay
python -m app.market_data.rebuild --account 2      # dry run: what a re-download would delete
python -m app.market_data.rebuild --account 2 --yes
```

`rebuild` deletes one account's bars and analysis so the worker downloads them again, e.g.
after a time-conversion fix. Run the worker for that broker afterwards.

The API binds to `127.0.0.1` only and requires login (Phase 8).

## Known limits

* The MetaTrader5 Python package does not expose trading-session times; they come from
  `app/market_data/sessions.py`.
* Broker DST rules (`server_dst`) are configuration: RCG `us`, Exness `none`. If a broker
  changes its server clock policy, update `brokers.adapter_config` and rebuild its history.
* "Suspicious" gaps are mostly exchange holidays and early closes; there is no holiday
  calendar yet.
* The broker's server-time offset is measured from live ticks. While markets are closed
  (weekends) a new account's history sync waits until the market reopens.
