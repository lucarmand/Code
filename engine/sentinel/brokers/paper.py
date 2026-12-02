"""In-memory paper broker. Fills at the latest known price; simulates stop/target per bar."""
from __future__ import annotations

import itertools
from datetime import datetime, timezone

from .base import Broker, OrderResult, Position


class PaperBroker(Broker):
    name = "paper"

    def __init__(self, equity: float, value_per_price: dict[str, float],
                 commission_per_lot: dict[str, float] | None = None):
        self.cash = float(equity)
        self.vpp = value_per_price
        self.comm = commission_per_lot or {}
        self.last: dict[str, float] = {}
        self._pos: dict[str, Position] = {}
        self._ids = itertools.count(1)
        self.closed: list[dict] = []

    def set_price(self, symbol: str, price: float) -> None:
        self.last[symbol] = price

    def equity(self) -> float:
        return self.cash + sum(self._upnl(p, self.last.get(p.symbol, p.entry)) for p in self._pos.values())

    def _upnl(self, p: Position, price: float) -> float:
        d = 1 if p.side == "long" else -1
        return (price - p.entry) * d * p.qty * self.vpp.get(p.symbol, 1.0)

    def positions(self) -> list[Position]:
        return list(self._pos.values())

    def place_bracket(self, symbol, side, qty, stop, target) -> OrderResult:
        if symbol in self._pos:
            return OrderResult(False, message="position already open")
        price = self.last.get(symbol)
        if price is None:
            return OrderResult(False, message="no price for paper fill")
        pid = f"P{next(self._ids)}"
        self._pos[symbol] = Position(pid, symbol, side, qty, price, stop, target, datetime.now(timezone.utc))
        return OrderResult(True, pid, price, "paper fill")

    def modify_stop(self, position, new_stop) -> bool:
        p = self._pos.get(position.symbol)
        if not p:
            return False
        p.stop = new_stop
        return True

    def close(self, position, price: float | None = None, why: str = "close") -> bool:
        p = self._pos.pop(position.symbol, None)
        if not p:
            return False
        px = price if price is not None else self.last.get(p.symbol, p.entry)
        pnl = self._upnl(p, px) - self.comm.get(p.symbol, 0.0) * p.qty
        self.cash += pnl
        self.closed.append({"symbol": p.symbol, "side": p.side, "entry": p.entry, "exit": px,
                            "qty": p.qty, "pnl": pnl, "why": why})
        return True

    def on_bar(self, symbol: str, high: float, low: float, close: float) -> dict | None:
        """Check stop/target against a closed bar (stop assumed first if both touched)."""
        p = self._pos.get(symbol)
        self.last[symbol] = close
        if not p:
            return None
        hit_stop = p.stop is not None and (low <= p.stop if p.side == "long" else high >= p.stop)
        hit_tgt = p.target is not None and (high >= p.target if p.side == "long" else low <= p.target)
        if hit_stop:
            self.close(p, p.stop, "stop")
        elif hit_tgt:
            self.close(p, p.target, "target")
        else:
            return None
        return self.closed[-1]
