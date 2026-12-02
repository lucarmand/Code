from __future__ import annotations

from ..config import InstrumentSpec
from .base import Broker, BrokerError, OrderResult, Position, Quote
from .paper import PaperBroker


def make_broker(cfg: dict, specs: dict[str, InstrumentSpec]) -> Broker:
    name = cfg.get("broker", "paper")
    if name == "paper":
        return PaperBroker(cfg.get("paper_equity", 10000),
                           {k: s.value_per_price for k, s in specs.items()},
                           {k: s.commission_per_lot for k, s in specs.items()})
    if name == "tradovate":
        from .tradovate import TradovateBroker
        return TradovateBroker(cfg.get("tradovate", {}), specs)
    if name == "tradelocker":
        from .tradelocker import TradeLockerBroker
        return TradeLockerBroker(cfg.get("tradelocker", {}), specs)
    raise BrokerError(f"Unknown broker '{name}'")


__all__ = ["Broker", "BrokerError", "OrderResult", "PaperBroker", "Position", "Quote", "make_broker"]
