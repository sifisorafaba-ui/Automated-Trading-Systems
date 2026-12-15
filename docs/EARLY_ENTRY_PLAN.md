# Early-entry strategy: rules and pass mark

Written 15 December 2026, before any early-entry result and before reading the three-year strict
retest. Changing anything here after results are seen must be recorded as a new version with the
reason, and the held-out period can then no longer decide.

## What it is

`early_entry`, rules `early-1.0`: a separate, versioned strategy (`app/strategies/early_entry.py`)
with its own parameters and reporting. It enters while an M5 bar is still forming. The strict
strategy is not changed. Execution stays off.

## Prepared opportunity

Created from completed bars only, with the strict strategy's own rules: fresh data, strict
D1/H4/H1 alignment, and a valid M15 setup (`bos_retest` or `zone_rejection`). It is not a signal.

- **Identity:** account, instrument, direction, setup type and M15 setup bar. Strict and early candidates for the same setup share it, so together they can open at most one position.
- **Expires** when the setup leaves the strict lookback (12 M15 bars) or the market closes.
- **Invalidated** when D1/H4/H1 alignment is lost; when the strict rules void the setup; or when a completed M1 bar closes beyond the setup's invalidation level. An invalidated setup never comes back.
- **Used** by the first entry, from either strategy.

## Triggers

Prices are for a BUY; a SELL mirrors them. "M1" means completed 1-minute bars, except for the live
break in A.

| | Trigger | Rule |
|---|---|---|
| A | `level_break` | Price trades above the high of the last completed M5 bar by 0.05 × M15 ATR |
| B | `momentum` | An M1 bar closes up with a body of at least 60% of its range, a range of at least 1.5 × M1 ATR(14), and a close above the last completed M5 high |
| C | `reclaim` | After the setup bar, price returns to within 0.25 × M15 ATR of the setup level or zone, and an M1 bar then closes back beyond it in the top 40% of its range |

Each is tested with and without one filter: price beyond the EMA20 of the last **completed** M5
bar. That makes **six variants and no more**.

## Checks at the moment of the trigger

Setup still valid; quote no older than 5 s (live only); stop and target by the strict formulas,
using the lowest price so far as the setup's extreme; stop no wider than 2 × H1 ATR; at least 2R
left to the target at the real fill price after spread. Then every existing gate: news, account,
portfolio, margin, exposure, emergency stop, duplicates.

## Backtest

- **Bars:** M1 for triggers, fills and exits; M5 to D1 for context, completed bars only.
- **Fills:** at the trigger price, or the M1 open if it gapped past, plus spread and half a spread of slippage. B and C fill at the next M1 open. Stops slip one spread. If one M1 bar touches both stop and target, it counts as the stop, including on the entry bar.
- **Costs:** recorded spread per bar, today's swap rates, configured commission (0).
- **Not modelled:** news blackouts and quote age. There is no historical calendar.

| Period | Data | Use |
|---|---|---|
| Development | RCG, Dec 2023–Dec 2024 | Choose **one** variant: highest mean R with at least 40 trades |
| Held out | RCG, Jan 2025–Dec 2026 | One test of that variant |
| Second check | Exness gold, Oct 2022–Nov 2023 | Not looked at until then; must not contradict |

## Pass mark

All of these, for the one chosen variant in the held-out period:

1. At least 100 trades.
2. Mean R per trade with a 95% bootstrap interval above 0.
3. Still positive with slippage doubled.
4. Not worse than the strict strategy over the same period.
5. Mean R not negative in the second check.

Also reported, whatever the outcome: all six variants in both periods; the result per
instrument; and, for setups both strategies traded, the paired difference in R.

If it fails, early entry stays off, and the result is recorded as a failure. Passing allows a
request to run it on demo. It is not evidence for live trading.

## Data correction made before any early-entry result (15 December 2026)

Exness recorded a spread of 0 for gold until late November 2022, plus a few bars up to 3 February 2023. This overlaps the start of the second check. Bars with a recorded spread of 0 are charged 0.20, the 2023 median. No rule, period or pass mark changes.

## Choice made on the development period (15 December 2026, before opening the held-out period)

**Chosen: `momentum_ema`**, the highest mean R with at least 40 trades. RCG, entries from
1 Dec 2023 to 31 Dec 2024, one position per instrument:

| Variant | Trades | Mean R | 95% interval |
|---|---|---|---|
| `level_break_ema` | 192 | -0.042 | -0.25 to +0.18 |
| `level_break` | 225 | -0.096 | -0.29 to +0.11 |
| **`momentum_ema`** | 115 | **+0.113** | -0.18 to +0.43 |
| `momentum` | 132 | +0.033 | -0.24 to +0.31 |
| `reclaim_ema` | 221 | -0.218 | -0.40 to -0.03 |
| `reclaim` | 328 | -0.248 | -0.39 to -0.09 |
| strict (live rules), same simulator | 133 | -0.072 | -0.34 to +0.21 |

The interval includes 0: this selects a variant and is not evidence that it works.

## Result (15 December 2026): failed

`momentum_ema`, one test on the held-out period, RCG, 1 Jan 2025 to 14 Dec 2026.

| Pass mark | Result | Met |
|---|---|---|
| At least 100 trades | 206 | yes |
| 95% interval of mean R above 0 | +0.081, interval -0.14 to +0.32 | **no** |
| Positive with slippage doubled | +0.028 (-0.20 to +0.26) | yes |
| Not worse than strict | +0.081 against +0.225; difference -0.14 (-0.48 to +0.20) | **no** |
| Second check not negative | -0.505 (-0.92 to +0.02), 27 trades | **no** |

All variants, mean R (95% interval), trades:

| Variant | Held out (RCG) | Second check (Exness gold) |
|---|---|---|
| `level_break_ema` | +0.097 (-0.07 to +0.28), 352 | -0.698 (-0.97 to -0.35), 42 |
| `level_break` | +0.074 (-0.08 to +0.23), 426 | -0.525 (-0.83 to -0.18), 52 |
| `momentum_ema` (chosen) | +0.081 (-0.14 to +0.32), 206 | -0.505 (-0.92 to +0.02), 27 |
| `momentum` | +0.054 (-0.16 to +0.28), 222 | -0.405 (-0.83 to +0.07), 32 |
| `reclaim_ema` | -0.135 (-0.29 to +0.02), 379 | -0.513 (-0.87 to -0.08), 40 |
| `reclaim` | -0.139 (-0.25 to -0.02), 613 | -0.487 (-0.73 to -0.21), 83 |
| strict | +0.225 (-0.02 to +0.47), 201 | -0.426 (-0.90 to +0.19), 24 |

Per instrument, held out:

| | `momentum_ema` | strict |
|---|---|---|
| XAUUSD | +0.376 (+0.00 to +0.76), 94 | +0.582 (+0.19 to +0.99), 86 |
| US30 | -0.286 (-0.64 to +0.11), 55 | -0.201 (-0.58 to +0.22), 55 |
| NAS100 | -0.049 (-0.45 to +0.40), 57 | +0.105 (-0.33 to +0.53), 60 |

Gold looks good in 2025–2026 for both strategies, but not in 2024 (about 0) nor in 2022–2023
(negative). Choosing gold now would be choosing after seeing the result.

Paired difference, early minus strict, setups both traded in the held-out period:
`momentum_ema` -0.151R (-0.41 to +0.10), 84 pairs, median lead 1 minute; `level_break_ema`
+0.051R (-0.13 to +0.24), 111 pairs, median lead 7 minutes. In the second check, 11
`momentum_ema` pairs differed by +0.019R.

Checks: all 115 development trades of the chosen variant were re-derived from the raw bars
(trigger, filter, fill, exit) without a mismatch. Account-level limits are not applied to either
strategy here. The held-out period is now used: a changed version needs new data to decide.
