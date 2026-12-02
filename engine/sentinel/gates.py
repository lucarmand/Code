"""SKEPTIC: tries to reject every plan. Any reason returned = no trade."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from typing import Any

from .config import InstrumentSpec
from .strategy import StrategyParams, TradePlan


@dataclass
class MarketContext:
    now: datetime                    # aware UTC
    bar_close_time: datetime         # aware UTC close time of the signal bar
    bid: float | None = None
    ask: float | None = None
    open_symbols: set[str] = field(default_factory=set)
    open_count: int = 0
    slippage_ticks: float = 1.0


def parse_windows(specs: list[str]) -> list[tuple[time, time]]:
    out = []
    for s in specs:
        a, b = s.split("-")
        out.append((time.fromisoformat(a.strip()), time.fromisoformat(b.strip())))
    return out


def in_windows(now: datetime, windows: list[tuple[time, time]]) -> bool:
    t = now.astimezone(timezone.utc).time()
    for a, b in windows:
        if (a <= t < b) if a <= b else (t >= a or t < b):   # supports overnight windows
            return True
    return False


def in_news_blackout(now: datetime, news_cfg: dict[str, Any]) -> str | None:
    before = timedelta(minutes=news_cfg.get("minutes_before", 0))
    after = timedelta(minutes=news_cfg.get("minutes_after", 0))
    for ev in news_cfg.get("events_utc") or []:
        t = datetime.fromisoformat(str(ev))
        t = t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t
        if t - before <= now <= t + after:
            return str(ev)
    return None


def skeptic(plan: TradePlan, ctx: MarketContext, spec: InstrumentSpec, risk_cfg: dict[str, Any],
            news_cfg: dict[str, Any], p: StrategyParams) -> list[str]:
    reasons: list[str] = []

    missing = plan.missing_fields("analyst")
    if missing:
        return [f"BLOCKED: plan missing {missing}"]

    age = (ctx.now - ctx.bar_close_time).total_seconds()
    if age > risk_cfg["max_data_age_sec"]:
        reasons.append(f"stale data: signal bar closed {age:.0f}s ago > {risk_cfg['max_data_age_sec']}s")
    if age < -5:
        reasons.append("signal bar closes in the future (clock skew or unclosed bar)")

    if not in_windows(ctx.now, parse_windows(risk_cfg["trading_hours_utc"])):
        reasons.append(f"outside trading hours {risk_cfg['trading_hours_utc']}")
    ev = in_news_blackout(ctx.now, news_cfg or {})
    if ev:
        reasons.append(f"news blackout around {ev}")

    if not (p.atr_regime_min <= plan.atr_ratio <= p.atr_regime_max):
        reasons.append(f"volatility regime {plan.atr_ratio:.2f} outside [{p.atr_regime_min}, {p.atr_regime_max}]")
    dist = plan.risk_per_unit
    if dist > p.max_stop_atr * plan.atr:
        reasons.append(f"stop {dist / plan.atr:.2f} ATR wider than {p.max_stop_atr} ATR")
    if plan.extension_atr > p.max_extension_atr:
        reasons.append(f"chasing: {plan.extension_atr:.2f} ATR from EMA > {p.max_extension_atr}")

    # Costs: real quote first; an assumed spread is allowed but recorded as evidence against.
    if ctx.bid is not None and ctx.ask is not None and ctx.ask >= ctx.bid:
        spread = ctx.ask - ctx.bid
    elif spec.assumed_spread_ticks is not None:
        spread = spec.assumed_spread_ticks * spec.tick_size
        plan.evidence_against.append(f"no live quote; spread assumed {spec.assumed_spread_ticks} ticks")
    else:
        return reasons + ["no spread evidence (no quote and no assumed_spread_ticks)"]
    slip = ctx.slippage_ticks * spec.tick_size
    plan.spread = spread
    plan.cost_per_lot = (spread + slip) * spec.value_per_price + spec.commission_per_lot
    cost_price = plan.cost_per_lot / spec.value_per_price

    if spread > risk_cfg["max_spread_pct_of_stop"] / 100 * dist:
        reasons.append(f"spread {spread / dist:.0%} of stop > {risk_cfg['max_spread_pct_of_stop']}%")
    reward = abs(plan.target - plan.entry)
    net_rr = (reward - cost_price) / (dist + cost_price)
    if net_rr < risk_cfg["min_reward_risk"]:
        reasons.append(f"net reward:risk {net_rr:.2f} < {risk_cfg['min_reward_risk']} after costs")

    if plan.symbol in ctx.open_symbols:
        reasons.append(f"already exposed to {plan.symbol}")
    if ctx.open_count >= risk_cfg["max_open_positions"]:
        reasons.append(f"{ctx.open_count} open positions >= max {risk_cfg['max_open_positions']}")
    return reasons
