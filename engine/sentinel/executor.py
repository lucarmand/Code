"""EXECUTOR: sends only fully-approved plans, exactly as approved. Never alters asset, side, size, stop or target."""
from __future__ import annotations

import math

from .brokers.base import Broker, OrderResult
from .config import InstrumentSpec
from .journal import Journal
from .pipeline import Decision


def round_to_tick(price: float, tick: float) -> float:
    decimals = max(0, -int(math.floor(math.log10(tick)))) + 2 if tick < 1 else 2
    return round(round(price / tick) * tick, decimals)


class Executor:
    def __init__(self, broker: Broker, armed: bool, journal: Journal | None):
        self.broker = broker
        self.armed = armed
        self.journal = journal

    def _log(self, event: str, **data) -> None:
        if self.journal:
            self.journal.log(event, **data)

    def execute(self, decision: Decision, spec: InstrumentSpec) -> OrderResult:
        plan = decision.plan
        if not decision.approved or plan is None:
            return OrderResult(False, message="refused: decision not approved")
        missing = plan.missing_fields("executor")
        if missing:
            self._log("EXECUTOR_REFUSED", symbol=plan.symbol, missing=missing)
            return OrderResult(False, message=f"refused: missing {missing}")
        if decision.qty <= 0 or decision.qty != plan.max_qty:
            self._log("EXECUTOR_REFUSED", symbol=plan.symbol, reason="size differs from Risk approval")
            return OrderResult(False, message="refused: size differs from Risk approval")

        stop = round_to_tick(plan.stop, spec.tick_size)
        target = round_to_tick(plan.target, spec.tick_size)
        mode = "LIVE" if self.armed else "PAPER"
        res = self.broker.place_bracket(plan.symbol, plan.side, plan.max_qty, stop, target)
        self._log("ORDER_SENT" if res.ok else "ORDER_FAILED", mode=mode, broker=self.broker.name,
                  symbol=plan.symbol, side=plan.side, qty=plan.max_qty, stop=stop, target=target,
                  order_id=res.order_id, fill=res.fill_price, message=res.message)
        return res
