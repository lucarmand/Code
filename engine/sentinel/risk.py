"""RISK: sizing, account limits and the kill switch. Risk may reduce or block, never increase."""
from __future__ import annotations

import json
import math
import os
from datetime import datetime, timedelta
from typing import Any

from .config import InstrumentSpec
from .strategy import TradePlan

DAILY = "DAILY_LOSS_LIMIT"
DRAWDOWN = "MAX_DRAWDOWN"


def day_key(now: datetime, reset_hour_utc: int) -> str:
    return (now - timedelta(hours=reset_hour_utc)).date().isoformat()


def floor_to_step(x: float, step: float) -> float:
    decimals = max(0, -int(math.floor(math.log10(step)))) if step < 1 else 0
    return round(math.floor(x / step + 1e-9) * step, decimals)


class RiskManager:
    def __init__(self, risk_cfg: dict[str, Any], state_path: str | None = None,
                 timeframe_minutes: int = 15):
        self.cfg = risk_cfg
        self.path = state_path
        self.tf = timeframe_minutes
        self.state: dict[str, Any] = {}
        if state_path and os.path.exists(state_path):
            with open(state_path, encoding="utf-8") as fh:
                self.state = json.load(fh)

    # ---------- persistence ----------
    def save(self) -> None:
        if not self.path:
            return
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self.state, fh, indent=2, default=str)
        os.replace(tmp, self.path)

    # ---------- account state ----------
    def roll_day(self, now: datetime, equity: float) -> bool:
        s = self.state
        s.setdefault("initial_equity", equity)
        s.setdefault("peak_equity", equity)
        s.setdefault("consecutive_losses", 0)
        s.setdefault("hard_halt", False)
        key = day_key(now, self.cfg["daily_reset_hour_utc"])
        if s.get("day_key") != key:
            s.update(day_key=key, day_start_equity=equity, trades_today=0, daily_halt=False)
            self.save()
            return True
        return False

    def drawdown_base(self) -> float:
        s = self.state
        return s["peak_equity"] if self.cfg["drawdown_mode"] == "trailing" else s["initial_equity"]

    def floors(self) -> tuple[float, float]:
        s = self.state
        day_floor = s["day_start_equity"] * (1 - self.cfg["max_daily_loss_pct"] / 100)
        dd_floor = self.drawdown_base() * (1 - self.cfg["max_drawdown_pct"] / 100)
        return day_floor, dd_floor

    def check(self, equity: float, now: datetime) -> str | None:
        """Update equity high and trip the kill switch. Returns the NEW trip reason, if any."""
        self.roll_day(now, equity)
        s = self.state
        if equity > s["peak_equity"]:
            s["peak_equity"] = equity
        day_floor, dd_floor = self.floors()
        trip = None
        if equity <= dd_floor and not s["hard_halt"]:
            s.update(hard_halt=True, halt_reason=f"{DRAWDOWN}: equity {equity:.2f} <= {dd_floor:.2f}",
                     halted_at=now.isoformat())
            trip = DRAWDOWN
        elif equity <= day_floor and not s["daily_halt"]:
            s.update(daily_halt=True, halt_reason=f"{DAILY}: equity {equity:.2f} <= {day_floor:.2f}",
                     halted_at=now.isoformat())
            trip = DAILY
        self.save()
        return trip

    def reset_hard_halt(self, equity: float) -> None:
        """Operator-only: re-arm after a max-drawdown halt. Re-bases the drawdown from current equity."""
        self.state.update(hard_halt=False, initial_equity=equity, peak_equity=equity, halt_reason=None)
        self.save()

    # ---------- per-trade gate ----------
    def can_trade(self, now: datetime) -> list[str]:
        s = self.state
        reasons = []
        if s.get("hard_halt"):
            reasons.append(f"KILL SWITCH (hard): {s.get('halt_reason')}")
        if s.get("daily_halt"):
            reasons.append(f"KILL SWITCH (daily): {s.get('halt_reason')}")
        if s.get("trades_today", 0) >= self.cfg["max_trades_per_day"]:
            reasons.append(f"max trades per day ({self.cfg['max_trades_per_day']}) reached")
        cd = s.get("cooldown_until")
        if cd and now < datetime.fromisoformat(cd):
            reasons.append(f"cooldown after {self.cfg['max_consecutive_losses']} straight losses until {cd}")
        return reasons

    def size(self, plan: TradePlan, equity: float, spec: InstrumentSpec,
             open_risk_cash: float = 0.0) -> tuple[float, list[str]]:
        if plan.cost_per_lot is None:
            return 0.0, ["no cost estimate from Skeptic"]
        loss_per_lot = plan.risk_per_unit * spec.value_per_price + plan.cost_per_lot
        if loss_per_lot <= 0:
            return 0.0, ["invalid loss per lot"]
        risk_cash = equity * self.cfg["risk_per_trade_pct"] / 100
        day_floor, dd_floor = self.floors()
        room = min(equity - day_floor, equity - dd_floor) - open_risk_cash
        budget = min(risk_cash, 0.9 * room)   # a full stop-out must not breach any limit
        notes = []
        if budget < risk_cash:
            notes.append(f"size reduced: only {room:.2f} left before a limit")
        if budget <= 0:
            return 0.0, ["no risk budget left before daily/drawdown limit"]
        raw = budget / loss_per_lot
        qty = min(floor_to_step(raw, spec.lot_step), spec.max_lot)
        if qty < spec.min_lot:
            return 0.0, [f"size {raw:.4f} below min lot {spec.min_lot}; rounding up would exceed risk"]
        return qty, notes

    # ---------- bookkeeping ----------
    def record_open(self) -> None:
        self.state["trades_today"] = self.state.get("trades_today", 0) + 1
        self.save()

    def record_close(self, pnl: float, now: datetime) -> None:
        s = self.state
        if pnl < 0:
            s["consecutive_losses"] = s.get("consecutive_losses", 0) + 1
            if s["consecutive_losses"] >= self.cfg["max_consecutive_losses"]:
                until = now + timedelta(minutes=self.tf * self.cfg["cooldown_bars"])
                s.update(cooldown_until=until.isoformat(), consecutive_losses=0)
        else:
            s["consecutive_losses"] = 0
        self.save()


def tighten_only(side: str, current: float | None, proposed: float) -> float | None:
    """Return the proposed stop only if it reduces risk; otherwise None."""
    if current is None:
        return None
    if side == "long" and proposed > current:
        return proposed
    if side == "short" and proposed < current:
        return proposed
    return None
