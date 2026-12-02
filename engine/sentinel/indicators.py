"""Indicators matching TradingView Pine definitions (SMA-seeded EMA, Wilder RMA)."""
from __future__ import annotations

import numpy as np
import pandas as pd


def _seeded_recursive(values: np.ndarray, n: int, alpha: float) -> np.ndarray:
    out = np.full(len(values), np.nan)
    valid = np.flatnonzero(~np.isnan(values))
    if len(valid) == 0:
        return out
    start = valid[0]
    if len(values) - start < n:
        return out
    seed_end = start + n - 1
    out[seed_end] = np.nanmean(values[start:seed_end + 1])
    prev = out[seed_end]
    for i in range(seed_end + 1, len(values)):
        v = values[i]
        if np.isnan(v):
            out[i] = prev
            continue
        prev = alpha * v + (1.0 - alpha) * prev
        out[i] = prev
    return out


def ema(src: pd.Series, n: int) -> pd.Series:
    return pd.Series(_seeded_recursive(src.to_numpy(dtype=float), n, 2.0 / (n + 1)), index=src.index)


def rma(src: pd.Series | np.ndarray, n: int) -> np.ndarray:
    arr = src.to_numpy(dtype=float) if isinstance(src, pd.Series) else np.asarray(src, dtype=float)
    return _seeded_recursive(arr, n, 1.0 / n)


def true_range(df: pd.DataFrame, handle_na: bool = True) -> np.ndarray:
    h, l, c = (df[k].to_numpy(dtype=float) for k in ("high", "low", "close"))
    prev_c = np.roll(c, 1)
    tr = np.maximum(h - l, np.maximum(np.abs(h - prev_c), np.abs(l - prev_c)))
    tr[0] = (h[0] - l[0]) if handle_na else np.nan
    return tr


def atr(df: pd.DataFrame, n: int) -> pd.Series:
    return pd.Series(rma(true_range(df, True), n), index=df.index)


def adx(df: pd.DataFrame, n: int) -> pd.Series:
    """Pine ta.dmi(n, n) ADX output."""
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    up = np.diff(h, prepend=np.nan)
    down = -np.diff(l, prepend=np.nan)
    plus_dm = np.where(np.isnan(up), np.nan, np.where((up > down) & (up > 0), up, 0.0))
    minus_dm = np.where(np.isnan(down), np.nan, np.where((down > up) & (down > 0), down, 0.0))
    tr_s = rma(true_range(df, False), n)
    with np.errstate(divide="ignore", invalid="ignore"):
        plus = pd.Series(100 * rma(plus_dm, n) / tr_s).ffill().to_numpy()
        minus = pd.Series(100 * rma(minus_dm, n) / tr_s).ffill().to_numpy()
        s = plus + minus
        dx = np.abs(plus - minus) / np.where(s == 0, 1, s)
    return pd.Series(100 * rma(dx, n), index=df.index)
