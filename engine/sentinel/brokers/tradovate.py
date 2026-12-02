"""Tradovate REST adapter (futures). Execution only: signals come from TradingView webhooks.

Endpoints follow Tradovate's public REST API (v1). Smoke-test every call on the DEMO
environment before going live; field names can change between API versions.
Credentials come from environment variables only.
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone

import requests

from ..config import InstrumentSpec
from .base import Broker, BrokerError, OrderResult, Position

HOSTS = {"demo": "https://demo.tradovateapi.com/v1", "live": "https://live.tradovateapi.com/v1"}
ENV_KEYS = ["TRADOVATE_USERNAME", "TRADOVATE_PASSWORD", "TRADOVATE_APP_ID", "TRADOVATE_APP_VERSION",
            "TRADOVATE_CID", "TRADOVATE_SECRET", "TRADOVATE_DEVICE_ID"]


class TradovateBroker(Broker):
    name = "tradovate"

    def __init__(self, cfg: dict, specs: dict[str, InstrumentSpec]):
        env = cfg.get("environment", "demo")
        if env not in HOSTS:
            raise BrokerError(f"tradovate.environment must be one of {list(HOSTS)}")
        self.base = HOSTS[env]
        self.account_name = cfg.get("account_name") or ""
        self.specs = specs
        self.by_broker_symbol = {(s.broker_symbol or s.name): s for s in specs.values()}
        self.token: str | None = None
        self.token_expiry = 0.0
        self.account_id: int | None = None
        self.account_spec: str | None = None
        self.brackets: dict[str, dict] = {}   # symbol -> {"stop_id":..,"target_id":..,"stop":..,"target":..}
        self.http = requests.Session()

    # ---------- plumbing ----------
    def _req(self, method: str, path: str, **kw):
        if self.token and time.time() > self.token_expiry - 300:
            self._renew()
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        r = self.http.request(method, self.base + path, headers=headers, timeout=10, **kw)
        if r.status_code >= 400:
            raise BrokerError(f"Tradovate {method} {path} -> HTTP {r.status_code}: {r.text[:300]}")
        data = r.json() if r.content else {}
        if isinstance(data, dict) and (data.get("errorText") or data.get("failureReason")):
            raise BrokerError(f"Tradovate {path}: {data.get('errorText') or data.get('failureText') or data}")
        return data

    def connect(self) -> None:
        missing = [k for k in ENV_KEYS if not os.environ.get(k)]
        if missing:
            raise BrokerError(f"Missing Tradovate credentials in environment: {missing}")
        body = {
            "name": os.environ["TRADOVATE_USERNAME"], "password": os.environ["TRADOVATE_PASSWORD"],
            "appId": os.environ["TRADOVATE_APP_ID"], "appVersion": os.environ["TRADOVATE_APP_VERSION"],
            "cid": int(os.environ["TRADOVATE_CID"]), "sec": os.environ["TRADOVATE_SECRET"],
            "deviceId": os.environ["TRADOVATE_DEVICE_ID"],
        }
        data = self._req("POST", "/auth/accesstokenrequest", json=body)
        if "p-ticket" in data:
            raise BrokerError("Tradovate rate-limited the login (p-ticket). Wait p-time seconds; not retrying.")
        if "accessToken" not in data:
            raise BrokerError(f"Tradovate auth failed: {data}")
        self._set_token(data)
        accounts = self._req("GET", "/account/list")
        acct = next((a for a in accounts if not self.account_name or a["name"] == self.account_name), None)
        if not acct:
            raise BrokerError(f"Tradovate account '{self.account_name}' not found")
        self.account_id, self.account_spec = acct["id"], acct["name"]

    def _set_token(self, data: dict) -> None:
        self.token = data["accessToken"]
        exp = data.get("expirationTime")
        self.token_expiry = (datetime.fromisoformat(exp.replace("Z", "+00:00")).timestamp()
                             if exp else time.time() + 3600)

    def _renew(self) -> None:
        tok, self.token_expiry = self.token, float("inf")   # avoid recursion inside _req
        r = self.http.get(self.base + "/auth/renewaccesstoken",
                          headers={"Authorization": f"Bearer {tok}"}, timeout=10)
        if r.status_code >= 400 or "accessToken" not in r.json():
            raise BrokerError("Tradovate token renewal failed; stopping")
        self._set_token(r.json())

    # ---------- account ----------
    def equity(self) -> float:
        snap = self._req("POST", "/cashBalance/getcashbalancesnapshot", json={"accountId": self.account_id})
        for key in ("netLiq", "netLiquidatingValue"):
            if snap.get(key) is not None:
                return float(snap[key])
        if snap.get("totalCashValue") is not None:
            return float(snap["totalCashValue"]) + float(snap.get("openPnL") or 0.0)
        raise BrokerError(f"Cannot read equity from cash balance snapshot: {sorted(snap)}")

    def positions(self) -> list[Position]:
        out = []
        for p in self._req("GET", "/position/list"):
            if p.get("accountId") != self.account_id or not p.get("netPos"):
                continue
            contract = self._req("GET", "/contract/item", params={"id": p["contractId"]})
            spec = self.by_broker_symbol.get(contract.get("name"))
            if not spec:
                continue
            br = self.brackets.get(spec.name, {})
            out.append(Position(
                id=str(p["contractId"]), symbol=spec.name, side="long" if p["netPos"] > 0 else "short",
                qty=abs(p["netPos"]), entry=float(p.get("netPrice") or 0.0),
                stop=br.get("stop"), target=br.get("target"),
                open_time=br.get("open_time")))
        return out

    # ---------- orders ----------
    def place_bracket(self, symbol, side, qty, stop, target) -> OrderResult:
        spec = self.specs[symbol]
        exit_action = "Sell" if side == "long" else "Buy"
        body = {
            "accountSpec": self.account_spec, "accountId": self.account_id,
            "action": "Buy" if side == "long" else "Sell",
            "symbol": spec.broker_symbol or spec.name, "orderQty": int(qty),
            "orderType": "Market", "isAutomated": True,
            "bracket1": {"action": exit_action, "orderType": "Stop", "stopPrice": stop},
            "bracket2": {"action": exit_action, "orderType": "Limit", "price": target},
        }
        try:
            data = self._req("POST", "/order/placeOSO", json=body)
        except BrokerError as e:
            return OrderResult(False, message=str(e))
        if not data.get("orderId"):
            return OrderResult(False, message=f"placeOSO returned no orderId: {data}")
        self.brackets[symbol] = {"stop_id": data.get("oso1Id"), "target_id": data.get("oso2Id"),
                                 "stop": stop, "target": target, "qty": int(qty),
                                 "open_time": datetime.now(timezone.utc)}
        return OrderResult(True, str(data["orderId"]), None, "submitted")

    def modify_stop(self, position, new_stop) -> bool:
        br = self.brackets.get(position.symbol)
        if not br or not br.get("stop_id"):
            raise BrokerError(f"No known stop order for {position.symbol}; refusing to guess")
        self._req("POST", "/order/modifyorder", json={
            "orderId": br["stop_id"], "orderQty": br["qty"], "orderType": "Stop",
            "stopPrice": new_stop, "isAutomated": True})
        br["stop"] = new_stop
        return True

    def close(self, position) -> bool:
        self._req("POST", "/order/liquidateposition",
                  json={"accountId": self.account_id, "contractId": int(position.id), "admin": False})
        self.brackets.pop(position.symbol, None)
        return True
