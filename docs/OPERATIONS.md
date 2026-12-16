# Operations runbook

Day-to-day running, failure recovery, backups, alerts and the move to a Windows VPS.
Everything here is for the **demo** accounts. Live trading stays blocked
(`LIVE_TRADING_ALLOWED=false`, `ALLOW_LIVE_ACCOUNT_CONNECTION=false`) until every readiness
check passes *and* you decide, outside this system, to go further.

## 1. Daily operation

| Task | How |
|---|---|
| Start everything | Open both MT5 terminals (Algo Trading on), then `powershell -ExecutionPolicy Bypass -File scripts\start_trading.ps1`. It starts Docker/PostgreSQL, the worker supervisor and the API, then opens the dashboard. |
| Check health | Dashboard → **System** (heartbeats, Algo Trading, data freshness, errors) and **Validation** (readiness checklist, forward test). |
| Stop new entries | Dashboard → Controls → *Disable automated trading* (positions stay protected and monitored). |
| **Emergency stop** | Dashboard → Controls → *Emergency stop* (operator role, reason required). Blocks all new entries at once on both brokers. Open positions keep their stops and are still monitored. Closing them is a separate action: *Close all positions*. |
| Resume after an emergency stop | Find and fix the cause first (System page, `logs/alerts.log`), then *Clear emergency stop* and *Enable*. |
| Stop the system | Close the "Trading workers" and "Trading API" windows. Positions at the brokers keep their broker-side stops and targets. On the next start, the workers reconcile them. |
| News calendar | Dashboard Overview shows upcoming events. It refreshes itself from the official US schedules; check `logs/alerts.log` and the readiness news check if it stops. Add non-official events (ISM, speeches) through a CSV (README). |
| Weekly | `python -m app.validation.forward --account 2` and `--account 3` (forward report and parity), then `python -m app.validation.readiness`. |

Only you open the MT5 terminals: workers never start them (`MT5_AUTO_LAUNCH=false`). A closed
terminal pauses that broker only.

## 2. Logs

| File | Contents |
|---|---|
| `logs/supervisor.log` | Worker starts, exits and restarts; alert monitor. |
| `logs/worker-<broker>.log` | Each worker's cycle: heartbeat, data, analysis, signals, risk, orders, monitor. |
| `logs/alerts.log` | Every alert raised (see 3). |
| `logs/app.log` | API and dashboard requests, operator actions. |
| Database `audit_events` | Permanent audit trail of every decision, order and operator action; shown on the System page. |

## 3. Alerts

The supervisor checks every 30 s (`ALERT_CHECK_S`) and raises an alert for:

* every **critical** audit event: unprotected position, emergency close, failed close, emergency stop, monitor failure, live account blocked;
* a worker process exiting or freezing (it is restarted automatically with back-off);
* an account with no heartbeat for 5 minutes while markets are open (terminal closed, Algo Trading off, worker down), and when it recovers;
* the database becoming unreachable, and when it recovers.

Alerts always go to `logs/alerts.log`. You can also turn on:

* `ALERT_DESKTOP=true`: a Windows notification on this PC or the VPS;
* `ALERT_WEBHOOK_URL=https://...`: a JSON POST `{"text": "..."}` to a webhook you control. Slack incoming webhooks, ntfy.sh topics, Teams and Discord-style endpoints accept this shape. A webhook reaches your phone when you're away from the PC.

Repeats of the same alert are suppressed for 30 minutes.

## 4. Backups and restore

* Backup: `powershell -ExecutionPolicy Bypass -File scripts\backup_db.ps1`. It writes `backups\trading-<UTC>.dump`, verifies the archive, and keeps the newest 14.
* Schedule it daily. On this PC, from an elevated PowerShell (your decision, not done automatically):
  `schtasks /Create /SC DAILY /ST 23:30 /TN "Trading DB backup" /TR "powershell -ExecutionPolicy Bypass -File C:\dev\Automated-Trading-System\scripts\backup_db.ps1"`
* Copy `backups\` off the machine regularly (OneDrive or another disk). A backup on the same disk doesn't protect against losing the disk.
* Restore: stop workers and API, then run `powershell -ExecutionPolicy Bypass -File scripts\restore_db.ps1 -File backups\trading-<time>.dump` and type `RESTORE`. Start again. The workers reconcile open positions against both brokers on their first cycle.
* What is not in the database: `.env` (keep a private copy, never in git or chat), `data/` (signing key, caches) and `reports/`.

## 5. Recovery procedures

**Why is it not trading?** Open the dashboard's **Live status** page. It names anything that stops
new trades (switches, emergency stop, news, a disconnected worker) and what the strategy is waiting
for on each market. **Strategies** shows why past signals were refused and has each strategy's
switch.

| Failure | What happens automatically | What you do |
|---|---|---|
| MT5 terminal closed or disconnected | That worker reports disconnected and retries. The other broker continues. Alert after 5 min. | Reopen the terminal, log in and turn Algo Trading on. |
| Algo Trading turned off in MT5 | Entries for that broker are refused before any order (retcode 10027 is detected up front). | Turn it back on in the terminal. |
| Worker crash | The supervisor restarts it (5 s → 5 min back-off). Alert raised. | Check `logs/worker-<broker>.log` if it repeats. |
| Database down | Workers log errors and place no orders. Broker-side stops still protect positions. Alert raised. | `docker compose up -d db`. Restore from backup if the data is damaged. |
| Order timeout / no response / crash while sending | The order is never sent again. The monitor looks for it at the broker: adopts the position, records the close, or marks it FAILED after 3 min without a trace. Its risk stays held until then. | Nothing; review the trade's events. |
| Terminal frozen | After 2 min (`WORKER_HANG_S`) the supervisor restarts that worker. The other broker is not affected. Broker-side stops stay in place. Alert raised. | Check that the terminal responds; restart it if it doesn't. |
| Open trade missing from the broker's list, no closing deal | Kept open and its risk held. Critical alert after 5 min. After 60 min recorded as closed, reason `unknown`; adopted again if it reappears. | Check the ticket in MT5. |
| One broker's worker stopped | The other broker places **no new trades** once the stopped account's balance is 5 min old, because the combined risk is unknown. Open trades stay protected. | Start it again. |
| Entries refused with `quote_fresh` | The last quote is more than 30 s old, or the PC clock is wrong by that much. | Outside quiet hours, synchronise the Windows clock. |
| Stop missing or loosened at the broker | The monitor re-attaches it. If it can't, the position is closed (emergency close). Critical alert. | Review why (manual edit in MT5? broker rejection?). |
| Partial fill | The trade records the filled volume (PARTIAL_FILL event); risk is based on what was filled. | Nothing. |
| PC restart or sleep | Everything stops; broker-side stops remain. | Start again (section 1). Disable sleep on the trading machine. |

## 6. Windows VPS deployment

To move to another PC, follow [MOVING.md](MOVING.md) instead.

1. VPS: Windows Server 2022 or Windows 11, 4 vCPU / 8 GB, in a London or New York region (close to both brokers' servers). Keep it updated with Windows Update. Open RDP only, restricted to your IP. Use a strong admin password and an account without admin rights for daily use.
2. Install Docker Desktop (or PostgreSQL 16 natively), Python 3.13, Git and both MT5 terminals. Log in to each demo account, turn Algo Trading on, and tick "Allow algorithmic trading" in the terminal options.
3. Copy the project (without `.venv`, `data/`, `logs/`, `reports/`), run `python -m venv .venv` and `.venv\Scripts\pip install -r requirements.txt`, then build the dashboard with `cd dashboard; npm ci; npm run build`.
4. Create `.env` from `.env.example`:
   * set a new `POSTGRES_PASSWORD` and the matching `DATABASE_URL`, not the local default;
   * set the terminal paths;
   * set `ALERT_WEBHOOK_URL`;
   * leave the live flags false.
5. Run `alembic upgrade head`, then restore the latest backup if you want history (section 4).
6. Create the dashboard user: `python -m app.auth.users add <name> --role operator` (you type the password).
7. Autostart: a Task Scheduler task "At log on" for the trading user running `scripts\start_trading.ps1`, plus the daily backup task. Turn off sleep and hibernation. Set Windows Update active hours so the machine doesn't restart during trading.
8. Keep the dashboard private:
   * the API stays on `127.0.0.1`;
   * view the dashboard over RDP, or through an SSH tunnel / Tailscale from your own PC;
   * never open port 8000 or the database port to the internet.
9. Run `python -m app.validation.readiness` on the VPS and resolve every FAIL.
10. Run the forward test there for the full observation period. Results from the PC don't carry over to new infrastructure.

## 7. Readiness for live use

The rules of the demo test are in `docs/DEMO_TEST_PLAN.md`.

`python -m app.validation.readiness` (also on the dashboard **Validation** page) evaluates
spec section 13.1 plus operations and security checks:

* PASS: met.
* FAIL: must be fixed.
* PENDING: needs more time or evidence; nothing is wrong.
* WARN: works, but fix it before live use.

The forward test requires at least 56 days and at least 30 closed demo trades per account. Live
signals must match the backtest replay at least 90% of the time. Live results must also be
consistent with the backtest.

All checks passing **does not** enable live trading and is not a profitability claim. Moving
real money is a separate decision. It needs:

* the broker permissions and regulatory checks in spec section 18;
* a deliberate change of the live flags;
* a new, smaller risk setting for the first live period.
