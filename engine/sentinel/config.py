"""Config loading. Missing limits are an error, never a default."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import yaml

REQUIRED: dict[str, list[str]] = {
    "risk": [
        "risk_per_trade_pct", "max_daily_loss_pct", "max_drawdown_pct", "drawdown_mode",
        "max_open_positions", "max_trades_per_day", "max_consecutive_losses", "cooldown_bars",
        "min_reward_risk", "max_spread_pct_of_stop", "max_data_age_sec",
        "daily_reset_hour_utc", "trading_hours_utc",
    ],
    "strategy": [
        "ema_fast", "ema_mid", "ema_trend", "trend_slope_bars", "adx_len", "adx_min", "atr_len",
        "pullback_bars", "stop_buffer_atr", "min_stop_atr", "max_stop_atr", "max_extension_atr",
        "target_r", "breakeven_r", "trail_start_r", "trail_atr", "max_bars_in_trade",
        "atr_regime_len", "atr_regime_min", "atr_regime_max",
    ],
}
INSTRUMENT_KEYS = ["tick_size", "tick_value", "lot_step", "min_lot", "max_lot", "commission_per_lot"]


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class InstrumentSpec:
    name: str
    tick_size: float
    tick_value: float
    lot_step: float
    min_lot: float
    max_lot: float
    commission_per_lot: float
    tv_symbol: str | None = None
    broker_symbol: str | None = None
    assumed_spread_ticks: float | None = None

    @property
    def value_per_price(self) -> float:
        """Account currency per 1.0 price unit per 1 lot/contract."""
        return self.tick_value / self.tick_size

    @classmethod
    def from_dict(cls, name: str, d: dict[str, Any]) -> "InstrumentSpec":
        return cls(
            name=name,
            tick_size=float(d["tick_size"]),
            tick_value=float(d["tick_value"]),
            lot_step=float(d["lot_step"]),
            min_lot=float(d["min_lot"]),
            max_lot=float(d["max_lot"]),
            commission_per_lot=float(d["commission_per_lot"]),
            tv_symbol=d.get("tv_symbol"),
            broker_symbol=d.get("broker_symbol"),
            assumed_spread_ticks=(None if d.get("assumed_spread_ticks") is None
                                  else float(d["assumed_spread_ticks"])),
        )


def validate(cfg: dict[str, Any]) -> None:
    missing: list[str] = []
    for section, keys in REQUIRED.items():
        sec = cfg.get(section)
        if not isinstance(sec, dict):
            missing.append(section)
            continue
        missing += [f"{section}.{k}" for k in keys if sec.get(k) is None]
    instruments = cfg.get("instruments")
    if not instruments:
        missing.append("instruments")
    else:
        for name, spec in instruments.items():
            missing += [f"instruments.{name}.{k}" for k in INSTRUMENT_KEYS if (spec or {}).get(k) is None]
    if missing:
        raise ConfigError("Missing required config values (never inferred): " + ", ".join(missing))

    r = cfg["risk"]
    checks = [
        (0 < r["risk_per_trade_pct"] <= 2, "risk.risk_per_trade_pct must be in (0, 2]"),
        (0 < r["max_daily_loss_pct"] <= 10, "risk.max_daily_loss_pct must be in (0, 10]"),
        (0 < r["max_drawdown_pct"] <= 30, "risk.max_drawdown_pct must be in (0, 30]"),
        (r["risk_per_trade_pct"] < r["max_daily_loss_pct"], "risk per trade must be below the daily loss limit"),
        (r["drawdown_mode"] in ("static", "trailing"), "risk.drawdown_mode must be static|trailing"),
        (0 <= r["daily_reset_hour_utc"] <= 23, "risk.daily_reset_hour_utc must be 0..23"),
        (cfg.get("mode", "paper") in ("paper", "live"), "mode must be paper|live"),
    ]
    for ok, msg in checks:
        if not ok:
            raise ConfigError(msg)


def load_config(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}
    validate(cfg)
    return cfg


def instrument_specs(cfg: dict[str, Any]) -> dict[str, InstrumentSpec]:
    return {name: InstrumentSpec.from_dict(name, d) for name, d in cfg["instruments"].items()}


def resolve_symbol(specs: dict[str, InstrumentSpec], raw: str) -> InstrumentSpec | None:
    """Map a TradingView/broker ticker (e.g. 'MES1!', 'OANDA:EURUSD') to a configured instrument."""
    raw = raw.split(":")[-1].strip().upper()
    for spec in specs.values():
        if raw in {spec.name.upper(), (spec.tv_symbol or "").upper(), (spec.broker_symbol or "").upper()}:
            return spec
    return None
