# Automated Trading System — Phase 6 (execution on demo)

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
**The system cannot place orders yet.** Broker workers read account data, symbols and price
history, validate every bar, run the technical analysis on each new bar, and evaluate the
`mtf_price_action` strategy on each new M5 bar, storing confirmed and rejected signals with
their full reasoning. Automated trading is off by default and the API refuses to enable it
until the execution engine exists (Phase 6). **The strategy is not validated:** early replays
on 10 days of data were losing; see the Phase 9 backtest before relying on any signal.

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
* Health: http://127.0.0.1:8000/health → `status: healthy`, `trading_enabled: false`

## MT5 terminals (Phase 2)

1. Install **two separate MT5 terminals**, one from each broker's website, into separate
   folders, e.g. `C:\MT5\RCG` and `C:\MT5\Exness`. Two workers must never share a terminal.
2. Open each terminal and log in to a **demo** account (File → Login to Trade Account).
   Tick "Save password" so the terminal can reconnect by itself. Credentials stay in the
   terminal; this application never stores them.
3. In each terminal check Tools → Options → Charts → *Max bars in chart* is at least 100000
   (the first sync requests up to 10,000 M5 bars). To place orders (Phase 6), turn on the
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

What a worker does every cycle: reconnect if needed → refuse a **real-money** login
(`ALLOW_LIVE_ACCOUNT_CONNECTION=false`) or a terminal logged in to the **wrong broker** →
record balance/equity → discover/refresh symbols and contract specs (hourly, or right after
you change a mapping) → fetch new **completed** D1/H4/H1/M15/M5 bars, converted from broker
server time to UTC.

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
| POST | `/controls/enable` | refused (409) until Phase 6 |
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
| GET | `/risk/status` | limits, equity, daily loss, drawdown, open risk, lockout |
| GET | `/risk/decisions?signal_id=` | each signal's risk decision, size and all 15 gate results |
| PUT | `/risk/limits` | new version of the risk limits (starts unapproved) |
| POST | `/risk/limits/{id}/approve` | operator approval of the active limits |

## Analysis and maintenance commands

```powershell
python -m app.analysis.service                     # analyse all stored data now
python -m app.strategies.replay --account 3 --instrument NAS100 --days 10   # rough replay
python -m app.market_data.rebuild --account 2      # dry run: what a re-download would delete
python -m app.market_data.rebuild --account 2 --yes
```

`rebuild` deletes one account's bars and analysis so the worker downloads them again, e.g.
after a time-conversion fix. Run the worker for that broker afterwards.

No authentication yet — bind to `127.0.0.1` only. Auth is required before any VPS deployment.

## Known limits

* The MetaTrader5 Python package does not expose trading-session times; they come from
  `app/market_data/sessions.py`.
* Broker DST rules (`server_dst`) are configuration: RCG `us`, Exness `none`. If a broker
  changes its server clock policy, update `brokers.adapter_config` and rebuild its history.
* "Suspicious" gaps are mostly exchange holidays and early closes; there is no holiday
  calendar yet.
* The broker's server-time offset is measured from live ticks. While markets are closed
  (weekends) a new account's history sync waits until the market reopens.
