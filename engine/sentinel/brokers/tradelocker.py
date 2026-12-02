"""TradeLocker adapter via the official `tradelocker` Python package (pip install tradelocker).

Supports both native mode (engine pulls bars) and webhook mode. Smoke-test on a DEMO
account first; method names follow the package's public docs and may change by version.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pandas as pd

from ..config import InstrumentSpec
from .base import Broker, BrokerError, OrderResult, Position, Quote


class TradeLockerBroker(Broker):
    name = "tradelocker"
    supports_bars = True

    def __init__(self, cfg: dict, specs: dict[str, InstrumentSpec]):
        self.env = cfg.get("environment", "https://demo.tradelocker.com")
        self.specs = specs
        self.tl = None
        self._iid: dict[str, int] = {}
        self._sym_by_iid: dict[int, str] = {}

    def connect(self) -> None:
        try:
            from tradelocker import TLAPI  # type: ignore
        except ImportError as e:
            raise BrokerError("pip install tradelocker") from e
        keys = ["TRADELOCKER_USERNAME", "TRADELOCKER_PASSWORD", "TRADELOCKER_SERVER"]
        missing = [k for k in keys if not os.environ.get(k)]
        if missing:
            raise BrokerError(f"Missing TradeLocker credentials in environment: {missing}")
        self.tl = TLAPI(environment=self.env, username=os.environ["TRADELOCKER_USERNAME"],
                        password=os.environ["TRADELOCKER_PASSWORD"], server=os.environ["TRADELOCKER_SERVER"])
        for name, spec in self.specs.items():
            try:
                iid = self.tl.get_instrument_id_from_symbol_name(spec.broker_symbol or name)
            except Exception:  # noqa: BLE001 - instrument not offered by this broker
                continue
            if iid:
                self._iid[name] = int(iid)
                self._sym_by_iid[int(iid)] = name

    def _id(self, symbol: str) -> int:
        if symbol not in self._iid:
            raise BrokerError(f"{symbol} is not tradable on this TradeLocker account")
        return self._iid[symbol]

    def equity(self) -> float:
        st = self.tl.get_account_state()
        for key in ("projectedBalance", "equity", "balance"):
            if st.get(key) is not None:
                return float(st[key])
        raise BrokerError(f"Cannot read equity from account state: {sorted(st)}")

    def quote(self, symbol: str) -> Quote | None:
        iid = self._id(symbol)
        bid, ask = self.tl.get_latest_bid_price(iid), self.tl.get_latest_asking_price(iid)
        if bid is None or ask is None:
            return None
        return Quote(float(bid), float(ask), datetime.now(timezone.utc))

    def bars(self, symbol: str, timeframe_minutes: int, count: int) -> pd.DataFrame | None:
        days = max(2, int(count * timeframe_minutes / 1440 * 1.6) + 2)   # weekends/holidays
        df = self.tl.get_price_history(self._id(symbol), resolution=f"{timeframe_minutes}m",
                                       lookback_period=f"{days}D")
        if df is None or len(df) == 0:
            return None
        df = df.rename(columns={"t": "time", "o": "open", "h": "high", "l": "low", "c": "close", "v": "volume"})
        idx = pd.to_datetime(df["time"], unit="ms", utc=True)
        out = df[["open", "high", "low", "close"]].astype(float).set_index(idx)
        now = datetime.now(timezone.utc)
        out = out[out.index + timedelta(minutes=timeframe_minutes) <= now]   # closed bars only
        return out.tail(count)

    def positions(self) -> list[Position]:
        df = self.tl.get_all_positions()
        out = []
        if df is None or len(df) == 0:
            return out
        for _, r in df.iterrows():
            sym = self._sym_by_iid.get(int(r["tradableInstrumentId"]))
            if not sym:
                continue
            sl = r.get("stopLoss") if "stopLoss" in r else None
            tp = r.get("takeProfit") if "takeProfit" in r else None
            ot = r.get("openDate")
            out.append(Position(
                id=str(r["id"]), symbol=sym, side="long" if str(r["side"]).lower() == "buy" else "short",
                qty=float(r["qty"]), entry=float(r["avgPrice"]),
                stop=None if pd.isna(sl) else float(sl), target=None if pd.isna(tp) else float(tp),
                open_time=pd.to_datetime(int(ot), unit="ms", utc=True).to_pydatetime() if ot else None))
        return out

    def place_bracket(self, symbol, side, qty, stop, target) -> OrderResult:
        try:
            oid = self.tl.create_order(self._id(symbol), quantity=qty, side="buy" if side == "long" else "sell",
                                       type_="market", stop_loss=stop, stop_loss_type="absolute",
                                       take_profit=target, take_profit_type="absolute")
        except Exception as e:  # noqa: BLE001
            return OrderResult(False, message=f"create_order failed: {e}")
        if not oid:
            return OrderResult(False, message="create_order returned no id")
        return OrderResult(True, str(oid), None, "submitted")

    def modify_stop(self, position, new_stop) -> bool:
        return bool(self.tl.modify_position(int(position.id), {"stopLoss": new_stop}))

    def close(self, position) -> bool:
        return bool(self.tl.close_position(position_id=int(position.id)))
