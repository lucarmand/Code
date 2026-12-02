"""Bar-by-bar backtester that runs the SAME pipeline as live (Scout -> Analyst -> Skeptic -> Risk).

Conventions (conservative):
  * bars are BID prices; longs buy at ask (= bid + spread), shorts exit at ask
  * signals on bar close fill at the NEXT bar's open; stops/targets use levels from the plan
  * if a bar touches both stop and target, the stop is assumed hit first
  * gaps through a stop fill at the open (worse than the stop)
  * stop-management runs at bar close and applies from the next bar
  * kill switch and daily loss are checked on bar close equity

Usage:
  python -m sentinel.backtest --config ../config/sentinel.yaml --csv data/EURUSD_M15.csv --symbol EURUSD
  python -m sentinel.backtest --config ../config/sentinel.yaml --synthetic 30000 --symbol EURUSD
"""
from __future__ import annotations

import argparse
import json
import os
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import numpy as np
import pandas as pd

from .config import InstrumentSpec, instrument_specs, load_config
from .gates import MarketContext
from .pipeline import Pipeline
from .risk import RiskManager
from .strategy import StrategyParams, compute_features, evaluate, manage


@dataclass
class BTResult:
    trades: pd.DataFrame
    equity: pd.Series
    metrics: dict[str, Any]
    funnel: dict[str, int]
    reject_reasons: dict[str, int]


def load_csv(path: str, tz_offset_hours: float = 0.0) -> pd.DataFrame:
    df = pd.read_csv(path)
    df.columns = [c.strip().strip("<>").lower() for c in df.columns]   # MT5 exports use <DATE>,<TIME>
    if {"date", "time"} <= set(df.columns):
        df["time"] = df["date"].astype(str).str.replace(".", "-") + " " + df["time"].astype(str)
    elif "time" not in df.columns:
        for alt in ("datetime", "timestamp", "date"):
            if alt in df.columns:
                df = df.rename(columns={alt: "time"})
                break
    t = pd.to_datetime(df["time"], utc=True) - pd.Timedelta(hours=tz_offset_hours)
    out = df[["open", "high", "low", "close"]].astype(float)
    out.index = t
    return out.sort_index()


def synthetic(n: int = 30000, seed: int = 7, start_price: float = 1.1000, tf_minutes: int = 15) -> pd.DataFrame:
    """Regime-switching random walk for PLUMBING TESTS ONLY. Results on it say nothing about real edge."""
    rng = np.random.default_rng(seed)
    drift = np.zeros(n)
    i = 0
    while i < n:
        length = int(rng.integers(300, 1500))
        drift[i:i + length] = rng.choice([-1, 0, 1]) * rng.uniform(0.00002, 0.00006)
        i += length
    vol = 0.0006 * np.exp(np.cumsum(rng.normal(0, 0.02, n)).clip(-1, 1))
    rets = drift + rng.normal(0, 1, n) * vol
    close = start_price * np.exp(np.cumsum(rets))
    open_ = np.concatenate([[start_price], close[:-1]])
    wick = np.abs(rng.normal(0, 1, (2, n))) * vol * start_price * 0.6
    high = np.maximum(open_, close) + wick[0]
    low = np.minimum(open_, close) - wick[1]
    idx = pd.date_range("2024-01-01", periods=n, freq=f"{tf_minutes}min", tz="UTC")
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close}, index=idx)


def run_backtest(df: pd.DataFrame, spec: InstrumentSpec, params: StrategyParams, risk_cfg: dict[str, Any],
                 news_cfg: dict[str, Any] | None = None, spread: float | None = None,
                 slippage_ticks: float = 1.0, initial_equity: float = 10_000.0,
                 tf_minutes: int | None = None) -> BTResult:
    if tf_minutes is None:
        tf_minutes = int(pd.Series(df.index).diff().median().total_seconds() // 60)
    tf = timedelta(minutes=tf_minutes)
    if spread is None:
        spread = (spec.assumed_spread_ticks or 1) * spec.tick_size
    slip = slippage_ticks * spec.tick_size
    vpp = spec.value_per_price

    f = compute_features(df, params)
    risk = RiskManager(risk_cfg, None, tf_minutes)
    pipe = Pipeline(risk_cfg, news_cfg or {}, params, risk, journal=None)

    O, H, L, C = (f[k].to_numpy() for k in ("open", "high", "low", "close"))
    ATR = f["atr"].to_numpy()
    equity = initial_equity
    pos: dict[str, Any] | None = None
    pending = None
    trades: list[dict[str, Any]] = []
    curve = np.empty(len(f))

    def close_pos(i: int, price: float, why: str) -> None:
        nonlocal equity, pos
        d = 1 if pos["side"] == "long" else -1
        pnl = (price - pos["entry"]) * d * pos["qty"] * vpp - spec.commission_per_lot * pos["qty"]
        equity += pnl
        trades.append({**{k: pos[k] for k in ("side", "entry", "init_stop", "target", "qty", "entry_time")},
                       "exit": price, "exit_time": f.index[i], "why": why, "pnl": pnl,
                       "r": pnl / (pos["init_risk"] * pos["qty"] * vpp)})
        risk.record_close(pnl, f.index[i] + tf)
        pos = None

    for i in range(len(f)):
        t_close = f.index[i] + tf
        # 1) fill pending entry at this bar's open
        if pending is not None and pos is None:
            plan, qty = pending
            fill = O[i] + spread + slip if plan.side == "long" else O[i] - slip
            pos = {"side": plan.side, "entry": fill, "stop": plan.stop, "init_stop": plan.stop,
                   "target": plan.target, "qty": qty, "init_risk": abs(plan.entry - plan.stop),
                   "entry_i": i, "entry_time": f.index[i], "extreme": fill}
            pending = None

        # 2) intrabar stop / target
        if pos is not None:
            if pos["side"] == "long":
                if L[i] <= pos["stop"]:
                    close_pos(i, min(O[i], pos["stop"]) - slip, "stop")
                elif H[i] >= pos["target"]:
                    close_pos(i, max(O[i], pos["target"]), "target")
            else:
                if H[i] + spread >= pos["stop"]:
                    close_pos(i, max(O[i] + spread, pos["stop"]) + slip, "stop")
                elif L[i] + spread <= pos["target"]:
                    close_pos(i, min(O[i] + spread, pos["target"]), "target")

        # 3) kill switch on bar-close equity
        exit_px = None
        if pos is not None:
            exit_px = C[i] if pos["side"] == "long" else C[i] + spread
            d = 1 if pos["side"] == "long" else -1
            eq_now = equity + (exit_px - pos["entry"]) * d * pos["qty"] * vpp
        else:
            eq_now = equity
        if risk.check(eq_now, t_close) and pos is not None:
            close_pos(i, exit_px, "kill switch")
            eq_now = equity

        # 4) manage open position at bar close
        if pos is not None:
            pos["extreme"] = max(pos["extreme"], H[i]) if pos["side"] == "long" else min(pos["extreme"], L[i])
            new_stop, exit_now, _ = manage(pos["side"], pos["entry"], pos["stop"], pos["init_risk"],
                                           pos["extreme"], ATR[i], i - pos["entry_i"] + 1, params)
            if exit_now:
                close_pos(i, exit_px, "time exit")
                eq_now = equity
            else:
                pos["stop"] = new_stop

        # 5) new signal at bar close -> fills next bar
        if pos is None and pending is None and i < len(f) - 1:
            plan = evaluate(f, i, params, spec.name, t_close.isoformat(), "backtest")
            if plan is not None:
                ctx = MarketContext(now=t_close, bar_close_time=t_close, bid=C[i], ask=C[i] + spread,
                                    slippage_ticks=slippage_ticks)
                dec = pipe.decide(plan, ctx, eq_now, spec)
                if dec.approved:
                    pending = (plan, dec.qty)
                    risk.record_open()
        curve[i] = eq_now

    if pos is not None:
        close_pos(len(f) - 1, C[-1], "end of data")
        curve[-1] = equity

    tr = pd.DataFrame(trades)
    eq = pd.Series(curve, index=f.index, name="equity")
    pipe.funnel["traded"] = len(tr)
    return BTResult(tr, eq, metrics(tr, eq, initial_equity), dict(pipe.funnel), dict(pipe.reject_reasons))


def metrics(tr: pd.DataFrame, eq: pd.Series, initial: float) -> dict[str, Any]:
    if tr.empty:
        return {"trades": 0}
    wins, losses = tr[tr.pnl > 0], tr[tr.pnl <= 0]
    dd = (eq / eq.cummax() - 1).min()
    streak = longest = 0
    for p in tr.pnl:
        streak = streak + 1 if p <= 0 else 0
        longest = max(longest, streak)
    daily = eq.resample("1D").last().dropna().pct_change().dropna()
    sharpe = float(daily.mean() / daily.std() * np.sqrt(252)) if daily.std() > 0 else 0.0
    return {
        "trades": int(len(tr)),
        "win_rate": round(len(wins) / len(tr), 4),
        "avg_r": round(float(tr.r.mean()), 3),
        "expectancy_r": round(float(tr.r.mean()), 3),
        "profit_factor": round(float(wins.pnl.sum() / -losses.pnl.sum()), 3) if losses.pnl.sum() < 0 else None,
        "net_pnl": round(float(tr.pnl.sum()), 2),
        "return_pct": round(float((eq.iloc[-1] / initial - 1) * 100), 2),
        "max_drawdown_pct": round(float(dd * 100), 2),
        "longest_losing_streak": int(longest),
        "sharpe_daily": round(sharpe, 2),
        "exits": tr.why.value_counts().to_dict(),
    }


def monte_carlo(r: np.ndarray, runs: int = 2000, seed: int = 1) -> dict[str, float]:
    """Reshuffle trade R-multiples: how bad could the drawdown be with the same trades in another order?"""
    if len(r) < 10:
        return {}
    rng = np.random.default_rng(seed)
    dds = []
    for _ in range(runs):
        path = np.cumsum(rng.permutation(r))
        dds.append(float((np.maximum.accumulate(np.concatenate([[0], path]))[1:] - path).max()))
    return {"median_max_dd_r": round(float(np.median(dds)), 2),
            "p95_max_dd_r": round(float(np.percentile(dds, 95)), 2),
            "p99_max_dd_r": round(float(np.percentile(dds, 99)), 2)}


def walk_forward(df: pd.DataFrame, folds: int, **kw) -> list[dict[str, Any]]:
    """Same parameters on consecutive slices. An edge should hold in most folds, not just in total."""
    warm = kw["params"].warmup
    size = (len(df) - warm) // folds
    out = []
    for k in range(folds):
        a, b = k * size, warm + (k + 1) * size
        res = run_backtest(df.iloc[a:b], **kw)
        out.append({"fold": k + 1, "from": str(df.index[a + warm].date()), "to": str(df.index[b - 1].date()),
                    **{m: res.metrics.get(m) for m in ("trades", "win_rate", "expectancy_r",
                                                       "profit_factor", "max_drawdown_pct")}})
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description="Sentinel backtester")
    ap.add_argument("--config", required=True)
    ap.add_argument("--symbol", required=True, help="instrument name from config")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--csv", help="CSV with time,open,high,low,close (BID prices)")
    src.add_argument("--synthetic", type=int, help="N synthetic bars (plumbing test only)")
    ap.add_argument("--tz-offset-hours", type=float, default=0.0, help="CSV time zone offset vs UTC (MT5 server time is often +2/+3)")
    ap.add_argument("--spread", type=float, help="spread in price units (default: assumed_spread_ticks)")
    ap.add_argument("--slippage-ticks", type=float, default=1.0)
    ap.add_argument("--equity", type=float, default=10_000.0)
    ap.add_argument("--folds", type=int, default=4)
    ap.add_argument("--out", default="backtest_out")
    a = ap.parse_args()

    cfg = load_config(a.config)
    spec = instrument_specs(cfg)[a.symbol]
    params = StrategyParams.from_dict(cfg["strategy"])
    df = load_csv(a.csv, a.tz_offset_hours) if a.csv else synthetic(a.synthetic, tf_minutes=cfg["timeframe_minutes"])
    kw = dict(spec=spec, params=params, risk_cfg=cfg["risk"], news_cfg=cfg.get("news_blackout"),
              spread=a.spread, slippage_ticks=a.slippage_ticks, initial_equity=a.equity)
    res = run_backtest(df, **kw)
    report = {"metrics": res.metrics, "funnel": res.funnel, "reject_reasons": res.reject_reasons,
              "monte_carlo": monte_carlo(res.trades.r.to_numpy()) if not res.trades.empty else {},
              "walk_forward": walk_forward(df, a.folds, **kw) if a.folds > 1 else []}
    if a.synthetic:
        report["WARNING"] = "synthetic data: tests the plumbing, proves nothing about profitability"
    os.makedirs(a.out, exist_ok=True)
    res.trades.to_csv(os.path.join(a.out, "trades.csv"), index=False)
    res.equity.to_csv(os.path.join(a.out, "equity.csv"))
    with open(os.path.join(a.out, "report.json"), "w") as fh:
        json.dump(report, fh, indent=2, default=str)
    print(json.dumps(report, indent=2, default=str))


if __name__ == "__main__":
    main()
