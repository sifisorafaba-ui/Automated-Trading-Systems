import math

import numpy as np
import pandas as pd
import pytest

from app.analysis.indicators import atr, compute_all, ema, macd, rsi


def random_bars(n=400, seed=1) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    close = 2000 + np.cumsum(rng.normal(0, 3, n))
    open_ = np.r_[close[0], close[:-1]]
    high = np.maximum(open_, close) + rng.uniform(0, 4, n)
    low = np.minimum(open_, close) - rng.uniform(0, 4, n)
    idx = pd.date_range("2026-01-05", periods=n, freq="h", tz="UTC")
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close}, index=idx)


# ---- independent reference implementations (plain loops) -----------------------------
def ref_ema(x, n):
    out = [math.nan] * len(x)
    prev = sum(x[:n]) / n
    out[n - 1] = prev
    a = 2 / (n + 1)
    for i in range(n, len(x)):
        prev = a * x[i] + (1 - a) * prev
        out[i] = prev
    return out


def ref_rsi(x, n):
    gains = [max(x[i] - x[i - 1], 0) for i in range(1, len(x))]
    losses = [max(x[i - 1] - x[i], 0) for i in range(1, len(x))]
    out = [math.nan] * len(x)
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    out[n] = 100 - 100 / (1 + ag / al)
    for i in range(n, len(gains)):
        ag = (ag * (n - 1) + gains[i]) / n
        al = (al * (n - 1) + losses[i]) / n
        out[i + 1] = 100 - 100 / (1 + ag / al)
    return out


def ref_atr(h, lo, c, n):
    tr = [h[0] - lo[0]] + [max(h[i] - lo[i], abs(h[i] - c[i - 1]), abs(lo[i] - c[i - 1]))
                           for i in range(1, len(h))]
    out = [math.nan] * len(h)
    prev = sum(tr[:n]) / n
    out[n - 1] = prev
    for i in range(n, len(h)):
        prev = (prev * (n - 1) + tr[i]) / n
        out[i] = prev
    return out


def assert_series_close(actual: pd.Series, expected: list[float]):
    a = actual.to_numpy()
    e = np.array(expected, dtype=float)
    assert np.array_equal(np.isnan(a), np.isnan(e)), "warm-up NaNs differ"
    np.testing.assert_allclose(a[~np.isnan(a)], e[~np.isnan(e)], rtol=1e-10)


@pytest.mark.parametrize("n", [20, 50, 200])
def test_ema_matches_reference(n):
    df = random_bars()
    assert_series_close(ema(df["close"], n), ref_ema(list(df["close"]), n))


def test_rsi_matches_reference():
    df = random_bars()
    assert_series_close(rsi(df["close"], 14), ref_rsi(list(df["close"]), 14))


def test_atr_matches_reference():
    df = random_bars()
    assert_series_close(atr(df, 14), ref_atr(list(df["high"]), list(df["low"]),
                                             list(df["close"]), 14))


def test_edge_cases():
    idx = pd.date_range("2026-01-05", periods=60, freq="h", tz="UTC")
    flat = pd.Series(100.0, index=idx)
    assert ema(flat, 20).dropna().eq(100.0).all()
    assert rsi(flat, 14).dropna().eq(50.0).all()
    up = pd.Series(np.arange(60, dtype=float), index=idx)
    assert rsi(up, 14).dropna().eq(100.0).all()
    assert rsi(-up, 14).dropna().eq(0.0).all()
    bars = pd.DataFrame({"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0},
                        index=idx)
    assert atr(bars, 14).dropna().sub(2.0).abs().max() < 1e-12
    assert ema(flat, 20).iloc[:19].isna().all()  # no back-filled warm-up


def test_macd_definition():
    df = random_bars()
    m = macd(df["close"])
    line = ema(df["close"], 12) - ema(df["close"], 26)
    np.testing.assert_allclose(m["macd"].dropna(), line.dropna())
    first_signal = m["signal"].first_valid_index()
    assert df.index.get_loc(first_signal) == 25 + 9 - 1


def test_no_look_ahead():
    df = random_bars(500)
    full = compute_all(df)
    for n in (120, 250, 499):
        prefix = compute_all(df.iloc[:n])
        pd.testing.assert_frame_equal(prefix, full.iloc[:n])
