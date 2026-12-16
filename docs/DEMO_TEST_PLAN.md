# Demo forward test: rules and release gate

Written 16 December 2026, before the test starts. It answers two separate questions:

1. **Does the system work?** Stages 1 to 3 below.
2. **Does the strategy make money?** It has not shown that it does (three-year retest, 15 December
   2026). A clean demo run does not change that by itself.

## Where and when

- It runs on the computer the bot will stay on. Moving to another computer starts it again.
- Start it with `python -m app.validation.forward --start "reason"`, after the checks in stage 1.
- Demo accounts only. Real money stays blocked throughout.

## Stages

| Stage | What runs | Length | To pass |
|---|---|---|---|
| 1. Setup | Both brokers, trading off | 1 trading day | Full test suite passes on that computer; `readiness` shows no FAIL except the edge, forward and backtest items; smoke test places, verifies and closes one minimum demo order per broker |
| 2. One broker at a time | RCG alone, then Exness alone. Both workers run; trading is switched off on the other account | 3 trading days each | No CRITICAL event without an explanation; 95% of market hours running |
| 3. Both together | Both accounts | At least 56 days **and** 30 closed trades per account | The pass mark below |

Both workers must run in stage 2: with one stopped, the other refuses new trades because the
combined risk is unknown.

The test is marked as started at the beginning of stage 3. At last year's rate in the backtest
(about 59 trades on RCG and 81 on Exness), 30 trades per account take about 4 to 6 months.

## Pass mark for stage 3

| Measure | Required |
|---|---|
| Stops | Every opened trade had its stop confirmed at the broker; none left unprotected |
| Duplicates | No duplicate trade for a setup; no order sent twice |
| Risk | No trade above its approved risk; combined open risk never above the cap |
| Running time | At least 95% of market hours |
| Agreement with the backtest replay | At least 90% of signals identical; every difference explained |
| Unexplained CRITICAL events | None |
| Slippage | Average within half a spread on entry, as the backtests assume |
| Results | Reported with their 95% interval, next to the backtest. **No minimum**: this many trades cannot prove an edge |

## What restarts the test

- Changing the strategy's rules or settings, the risk limits, or the code that decides or trades.
- Moving to another computer.
- Less than 95% running time in any 4-week period.

Fixes to the dashboard or documents don't restart it. Every restart is recorded with its reason.
The emergency stop and other switches may be used at any time. Safety comes before the test; the
report lists each use.

## Weekly check (about 10 minutes)

1. `python -m app.validation.forward --account <id>` for each account.
2. Read the gaps, the CRITICAL events and every "live only" or "replay only" signal.
3. Copy the newest database backup off the computer.

## Failure tests

Run automatically by `tests/test_failure_drills.py` through both brokers' complete workers, with
simulated terminals:

| Situation | Expected and tested |
|---|---|
| Terminal disconnects with a trade open | Nothing assumed; stop checked again on return; other broker unaffected |
| Trade closed while disconnected | Recorded from the broker's deals |
| Prices stop moving | No new trade |
| Market gaps through the stop | The real loss is recorded and counts towards the limits |
| Order filled beyond its stop | Closed at once |
| News blackout | No new trades; open trades stay protected |
| Spread spike | No new trade in either direction |
| Unclear broker answer, or refusals | Sent once; looked up; risk released only when refused |
| Database outage | No orders; the broker keeps the stop; normal again afterwards |
| Signals on all six markets at once | Never above the trade and risk limits |
| One broker down | The other opens nothing new |
| Restart with a trade open | Stop checked, no second order |
| Three losses in a row | No more trades that day |
| Weekend | No decisions on frozen prices |

Simulated terminals don't prove how a real one behaves. During stage 2, do these once by hand at a
quiet time: close and reopen one terminal; switch Algo Trading off and on; disconnect the internet
for 3 minutes; press the emergency stop and reset it.

## Before any real money

All of these, and then still a separate decision by the operator:

1. Stage 3 passed.
2. A strategy with evidence of an edge after costs on data it was not chosen on (`edge` in the
   readiness check). Strict entry does not have it.
3. `readiness` shows every check as PASS.
4. The broker permissions and regulatory checks in spec section 18.
5. Written approval by the operator, with smaller limits for the first period.
