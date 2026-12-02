"""SCOUT (signal detection) + ANALYST (trade plan) + position management rules.

Strategy: trend-pullback continuation.
  Trend     close > EMA200, EMA50 > EMA200, EMA200 rising over N bars (mirror for shorts)
  Strength  ADX >= adx_min
  Pullback  in the last `pullback_bars` bars price tagged EMA20 but never closed through EMA50
  Trigger   close breaks the prior bar's high (low), closes beyond EMA20, bar body in trade direction
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from typing import Any

import numpy as np
import pandas as pd

from .indicators import adx, atr, ema


@dataclass(frozen=True)
class StrategyParams:
    ema_fast: int = 20
    ema_mid: int = 50
    ema_trend: int = 200
    trend_slope_bars: int = 10
    adx_len: int = 14
    adx_min: float = 20.0
    atr_len: int = 14
    pullback_bars: int = 5
    stop_buffer_atr: float = 0.25
    min_stop_atr: float = 0.75
    max_stop_atr: float = 3.0
    max_extension_atr: float = 1.5
    target_r: float = 2.0
    breakeven_r: float = 1.0
    trail_start_r: float = 1.5
    trail_atr: float = 2.5
    max_bars_in_trade: int = 40
    atr_regime_len: int = 100
    atr_regime_min: float = 0.6
    atr_regime_max: float = 2.5

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "StrategyParams":
        known = {f.name: f.type for f in fields(cls)}
        unknown = set(d) - set(known)
        if unknown:
            raise ValueError(f"Unknown strategy params: {sorted(unknown)}")
        return cls(**d)

    @property
    def warmup(self) -> int:
        return max(self.ema_trend * 3, self.atr_regime_len + self.atr_len * 10,
                   self.ema_trend + self.trend_slope_bars + 1)


@dataclass
class TradePlan:
    symbol: str
    side: str                       # "long" | "short"
    signal_time: str                # ISO-8601 UTC close time of the signal bar
    source: str                     # where the data came from
    entry: float                    # reference entry (signal close)
    stop: float
    target: float
    atr: float
    atr_ratio: float
    extension_atr: float
    reason: str
    entry_condition: str
    invalidation: str
    exit_rule: str
    evidence_against: list[str] = field(default_factory=list)
    known_risks: list[str] = field(default_factory=list)
    # filled by SKEPTIC
    spread: float | None = None
    cost_per_lot: float | None = None
    # filled by RISK
    max_qty: float | None = None
    approvals: dict[str, bool] = field(default_factory=dict)

    ANALYST_FIELDS = ("symbol", "side", "signal_time", "source", "entry", "stop", "target", "atr",
                      "reason", "entry_condition", "invalidation", "exit_rule")
    EXECUTOR_FIELDS = ANALYST_FIELDS + ("spread", "cost_per_lot", "max_qty")

    @property
    def risk_per_unit(self) -> float:
        return abs(self.entry - self.stop)

    @property
    def direction(self) -> int:
        return 1 if self.side == "long" else -1

    def missing_fields(self, stage: str = "analyst") -> list[str]:
        names = self.ANALYST_FIELDS if stage == "analyst" else self.EXECUTOR_FIELDS
        missing = []
        for n in names:
            v = getattr(self, n)
            if v is None or v == "" or (isinstance(v, float) and not np.isfinite(v)):
                missing.append(n)
        if stage == "analyst" and not missing:
            if self.side not in ("long", "short"):
                missing.append("side(valid)")
            elif self.direction * (self.entry - self.stop) <= 0:
                missing.append("stop(on the losing side of entry)")
            elif self.direction * (self.target - self.entry) <= 0:
                missing.append("target(on the winning side of entry)")
        if stage == "executor":
            missing += [f"approval:{k}" for k in ("analyst", "skeptic", "risk") if not self.approvals.get(k)]
        return missing

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_features(df: pd.DataFrame, p: StrategyParams) -> pd.DataFrame:
    f = df[["open", "high", "low", "close"]].astype(float).copy()
    f["ema_f"] = ema(f["close"], p.ema_fast)
    f["ema_m"] = ema(f["close"], p.ema_mid)
    f["ema_t"] = ema(f["close"], p.ema_trend)
    f["atr"] = atr(f, p.atr_len)
    f["adx"] = adx(f, p.adx_len)
    f["atr_ratio"] = f["atr"] / f["atr"].rolling(p.atr_regime_len).mean()
    return f


def scout(f: pd.DataFrame, i: int, p: StrategyParams) -> str | None:
    """Return 'long'/'short' if bar i (closed) is a setup trigger, else None."""
    n = p.pullback_bars
    if i < max(p.warmup, n + 1, p.trend_slope_bars):
        return None
    row = f.iloc[i]
    if not np.isfinite([row.ema_t, row.adx, row.atr, row.atr_ratio]).all():
        return None
    w = f.iloc[i - n:i]
    prev = f.iloc[i - 1]
    ema_t_past = f["ema_t"].iat[i - p.trend_slope_bars]
    if row.adx < p.adx_min:
        return None

    trend_up = row.close > row.ema_t and row.ema_m > row.ema_t and row.ema_t > ema_t_past
    if trend_up:
        touched = (w["low"] <= w["ema_f"]).any()
        shallow = (w["close"] > w["ema_m"]).all()
        trigger = row.close > prev.high and row.close > row.ema_f and row.close > row.open
        if touched and shallow and trigger:
            return "long"

    trend_dn = row.close < row.ema_t and row.ema_m < row.ema_t and row.ema_t < ema_t_past
    if trend_dn:
        touched = (w["high"] >= w["ema_f"]).any()
        shallow = (w["close"] < w["ema_m"]).all()
        trigger = row.close < prev.low and row.close < row.ema_f and row.close < row.open
        if touched and shallow and trigger:
            return "short"
    return None


def analyst(f: pd.DataFrame, i: int, side: str, p: StrategyParams, symbol: str,
            signal_time: str, source: str) -> TradePlan:
    row = f.iloc[i]
    a = float(row.atr)
    w = f.iloc[i - p.pullback_bars:i + 1]
    entry = float(row.close)
    if side == "long":
        raw_stop = float(w["low"].min()) - p.stop_buffer_atr * a
        dist = max(entry - raw_stop, p.min_stop_atr * a)
        stop, target = entry - dist, entry + p.target_r * dist
        extension = (entry - float(row.ema_f)) / a
    else:
        raw_stop = float(w["high"].max()) + p.stop_buffer_atr * a
        dist = max(raw_stop - entry, p.min_stop_atr * a)
        stop, target = entry + dist, entry - p.target_r * dist
        extension = (float(row.ema_f) - entry) / a

    against: list[str] = []
    if row.adx < f["adx"].iat[i - 1]:
        against.append("ADX falling on signal bar (trend strength fading)")
    if extension > 1.0:
        against.append(f"entry {extension:.2f} ATR beyond EMA{p.ema_fast} (late)")
    if row.atr_ratio > 0.8 * p.atr_regime_max:
        against.append(f"volatility elevated (ATR ratio {row.atr_ratio:.2f})")
    if row.atr_ratio < 1.2 * p.atr_regime_min:
        against.append(f"volatility thin (ATR ratio {row.atr_ratio:.2f})")
    if dist > 0.8 * p.max_stop_atr * a:
        against.append(f"wide stop ({dist / a:.2f} ATR)")

    word = "above" if side == "long" else "below"
    return TradePlan(
        symbol=symbol, side=side, signal_time=signal_time, source=source,
        entry=entry, stop=stop, target=target, atr=a, atr_ratio=float(row.atr_ratio),
        extension_atr=float(extension),
        reason=(f"{side} trend-pullback: EMA{p.ema_mid}/{p.ema_trend} aligned, ADX {row.adx:.1f}, "
                f"pullback tagged EMA{p.ema_fast}, momentum resumed"),
        entry_condition=f"market on next bar after close {word} prior bar extreme and EMA{p.ema_fast}",
        invalidation=f"price trades through {stop:.6g} (pullback extreme +/- {p.stop_buffer_atr} ATR)",
        exit_rule=(f"target {p.target_r}R; stop to breakeven at {p.breakeven_r}R; "
                   f"chandelier trail {p.trail_atr} ATR after {p.trail_start_r}R; "
                   f"time exit after {p.max_bars_in_trade} bars"),
        evidence_against=against,
        known_risks=["gap through stop", "slippage on news", "trend regime ending"],
    )


def evaluate(f: pd.DataFrame, i: int, p: StrategyParams, symbol: str, signal_time: str,
             source: str) -> TradePlan | None:
    side = scout(f, i, p)
    return None if side is None else analyst(f, i, side, p, symbol, signal_time, source)


def manage(side: str, entry: float, current_stop: float, init_risk: float, extreme: float,
           atr_now: float, bars_in_trade: int, p: StrategyParams) -> tuple[float, bool, str]:
    """Bar-close management. Returns (new_stop, exit_now, why). Stops only ever tighten.

    extreme: highest high (long) / lowest low (short) since entry.
    """
    if bars_in_trade >= p.max_bars_in_trade:
        return current_stop, True, "time exit"
    if init_risk <= 0 or not np.isfinite(atr_now):
        return current_stop, False, ""
    if side == "long":
        mfe = extreme - entry
        new = current_stop
        if mfe >= p.breakeven_r * init_risk:
            new = max(new, entry)
        if mfe >= p.trail_start_r * init_risk:
            new = max(new, extreme - p.trail_atr * atr_now)
    else:
        mfe = entry - extreme
        new = current_stop
        if mfe >= p.breakeven_r * init_risk:
            new = min(new, entry)
        if mfe >= p.trail_start_r * init_risk:
            new = min(new, extreme + p.trail_atr * atr_now)
    return new, False, ("stop tightened" if new != current_stop else "")
