"""Indicators: EMA, RSI, ATR, MACD.

Conventions (match MT5/TradingView defaults closely):
* EMA: seeded with the simple average of the first `n` values, then alpha = 2 / (n + 1).
* RSI and ATR: Wilder smoothing (alpha = 1 / n), seeded with a simple average.
* Values are NaN until enough bars exist (warm-up); nothing is back-filled.
Each output value at bar i depends only on bars <= i.
"""

import numpy as np
import pandas as pd


def _smooth(values: np.ndarray, n: int, alpha: float) -> np.ndarray:
    """Exponential smoothing seeded with an SMA of the first n valid values."""
    out = np.full(len(values), np.nan)
    valid = np.flatnonzero(~np.isnan(values))
    if len(valid) < n:
        return out
    start = valid[0]
    if np.isnan(values[start:start + n]).any():
        return out  # gaps inside the seed window: refuse rather than guess
    seed_end = start + n - 1
    prev = values[start:start + n].mean()
    out[seed_end] = prev
    rest = values[seed_end + 1:]
    if not np.isnan(rest).any():
        # Fast path: pandas' C implementation of the same recursion, seeded with the SMA.
        seeded = np.concatenate(([prev], rest))
        out[seed_end:] = pd.Series(seeded).ewm(alpha=alpha, adjust=False).mean().to_numpy()
        return out
    for i in range(seed_end + 1, len(values)):
        v = values[i]
        if np.isnan(v):
            out[i] = prev
            continue
        prev = prev + alpha * (v - prev)
        out[i] = prev
    return out


def ema(series: pd.Series, n: int) -> pd.Series:
    return pd.Series(_smooth(series.to_numpy(float), n, 2.0 / (n + 1)), index=series.index)


def true_range(df: pd.DataFrame) -> pd.Series:
    prev_close = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev_close).abs(),
                    (df["low"] - prev_close).abs()], axis=1).max(axis=1)
    tr.iloc[0] = df["high"].iloc[0] - df["low"].iloc[0]
    return tr


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    return pd.Series(_smooth(true_range(df).to_numpy(float), n, 1.0 / n), index=df.index)


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    change = close.diff().to_numpy(float)
    gains = np.where(np.isnan(change), np.nan, np.clip(change, 0, None))
    losses = np.where(np.isnan(change), np.nan, np.clip(-change, 0, None))
    avg_gain = _smooth(gains, n, 1.0 / n)
    avg_loss = _smooth(losses, n, 1.0 / n)
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = avg_gain / avg_loss
        out = 100.0 - 100.0 / (1.0 + rs)
    out = np.where(avg_loss == 0, np.where(avg_gain == 0, 50.0, 100.0), out)
    out = np.where(np.isnan(avg_gain), np.nan, out)
    return pd.Series(out, index=close.index)


def macd(close: pd.Series, fast: int = 12, slow: int = 26,
         signal: int = 9) -> pd.DataFrame:
    line = ema(close, fast) - ema(close, slow)
    sig = pd.Series(_smooth(line.to_numpy(float), signal, 2.0 / (signal + 1)),
                    index=close.index)
    return pd.DataFrame({"macd": line, "signal": sig, "hist": line - sig})


def compute_all(df: pd.DataFrame, ema_periods=(20, 50, 200), rsi_n: int = 14,
                atr_n: int = 14) -> pd.DataFrame:
    out = pd.DataFrame(index=df.index)
    for n in ema_periods:
        out[f"ema{n}"] = ema(df["close"], n)
    out[f"rsi{rsi_n}"] = rsi(df["close"], rsi_n)
    out[f"atr{atr_n}"] = atr(df, atr_n)
    m = macd(df["close"])
    out["macd"], out["macd_signal"], out["macd_hist"] = m["macd"], m["signal"], m["hist"]
    return out
