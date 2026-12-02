"""Broker adapter interface. Adapters translate; they never make trading decisions."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime

import pandas as pd


class BrokerError(Exception):
    """Raised on any failed call. The workflow stops instead of retrying endlessly."""


@dataclass
class Quote:
    bid: float
    ask: float
    time: datetime


@dataclass
class Position:
    id: str
    symbol: str          # configured instrument name
    side: str            # long | short
    qty: float
    entry: float
    stop: float | None
    target: float | None
    open_time: datetime | None = None


@dataclass
class OrderResult:
    ok: bool
    order_id: str | None = None
    fill_price: float | None = None
    message: str = ""


class Broker(ABC):
    name = "base"
    supports_bars = False

    def connect(self) -> None:  # noqa: B027 - optional hook
        pass

    @abstractmethod
    def equity(self) -> float: ...

    @abstractmethod
    def positions(self) -> list[Position]: ...

    def quote(self, symbol: str) -> Quote | None:
        return None

    def bars(self, symbol: str, timeframe_minutes: int, count: int) -> pd.DataFrame | None:
        """CLOSED bars only, index = bar open time (UTC), columns open/high/low/close."""
        return None

    @abstractmethod
    def place_bracket(self, symbol: str, side: str, qty: float, stop: float,
                      target: float) -> OrderResult: ...

    @abstractmethod
    def modify_stop(self, position: Position, new_stop: float) -> bool: ...

    @abstractmethod
    def close(self, position: Position) -> bool: ...

    def flatten_all(self) -> bool:
        ok = True
        for p in self.positions():
            ok = self.close(p) and ok
        return ok

    def open_risk_cash(self, value_per_price: dict[str, float]) -> float:
        """Cash lost if every open position hit its stop now (unknown stop = counted as full notional risk)."""
        total = 0.0
        for p in self.positions():
            vpp = value_per_price.get(p.symbol, 0.0)
            if p.stop is None:
                total += p.entry * p.qty * vpp
            else:
                total += max(0.0, (p.entry - p.stop) if p.side == "long" else (p.stop - p.entry)) * p.qty * vpp
        return total
