"""Sentinel engine: TradingView webhook receiver and/or native bar loop, with a kill-switch watchdog.

  python -m sentinel.app --config ../config/sentinel.yaml            # paper (default)
  python -m sentinel.app --config ../config/sentinel.yaml --arm      # live, only if mode: live AND allow_live: true
  python -m sentinel.app --config ../config/sentinel.yaml --reset-hard-halt

Endpoints (webhook mode):  POST /signal   GET /status   GET /health
"""
from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .brokers import Broker, BrokerError, PaperBroker, make_broker
from .config import instrument_specs, load_config, resolve_symbol
from .executor import Executor, round_to_tick
from .gates import MarketContext
from .journal import Journal
from .pipeline import Pipeline
from .risk import RiskManager, tighten_only
from .strategy import StrategyParams, TradePlan, compute_features, evaluate, manage

log = logging.getLogger("sentinel")
MAX_BODY = 16_384


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Engine:
    def __init__(self, cfg: dict[str, Any], arm: bool = False):
        self.cfg = cfg
        self.specs = instrument_specs(cfg)
        self.params = StrategyParams.from_dict(cfg["strategy"])
        self.tf = int(cfg["timeframe_minutes"])
        self.journal = Journal(cfg.get("journal_path"))
        self.risk = RiskManager(cfg["risk"], cfg.get("state_path"), self.tf)
        self.vpp = {k: s.value_per_price for k, s in self.specs.items()}
        self.armed = cfg.get("mode") == "live" and cfg.get("allow_live") is True and arm
        if arm and not self.armed:
            raise SystemExit("--arm refused: config needs `mode: live` AND `allow_live: true`")
        self.data_broker: Broker = make_broker(cfg, self.specs)
        if self.armed:
            self.exec_broker = self.data_broker
        elif isinstance(self.data_broker, PaperBroker):
            self.exec_broker = self.data_broker
        else:
            self.exec_broker = PaperBroker(cfg.get("paper_equity", 10000), self.vpp,
                                           {k: s.commission_per_lot for k, s in self.specs.items()})
        self.pipeline = Pipeline(cfg["risk"], cfg.get("news_blackout") or {}, self.params, self.risk, self.journal)
        self.executor = Executor(self.exec_broker, self.armed, self.journal)
        self.lock = threading.RLock()
        self.seen_ids: list[str] = []
        self.last_bar: dict[str, Any] = {}
        self.meta: dict[str, dict] = self.risk.state.setdefault("open_meta", {})
        self.halted_reason: str | None = None

    # ---------- lifecycle ----------
    def start(self) -> None:
        self.data_broker.connect()
        self.journal.log("ENGINE_START", mode="LIVE" if self.armed else "PAPER",
                         broker=self.data_broker.name, exec_broker=self.exec_broker.name,
                         signal_source=self.cfg.get("signal_source"), risk=self.cfg["risk"])
        if self.armed:
            log.warning("*** LIVE TRADING ARMED on %s ***", self.data_broker.name)
        self.guard()

    def guard(self) -> str | None:
        """Kill-switch watchdog: called every loop and before every decision."""
        with self.lock:
            equity = self.exec_broker.equity()
            trip = self.risk.check(equity, utcnow())
            if trip:
                self.journal.log("KILL_SWITCH", trigger=trip, equity=equity, reason=self.risk.state.get("halt_reason"))
                ok = self.exec_broker.flatten_all()
                self.journal.log("FLATTEN_ALL", ok=ok)
                log.error("KILL SWITCH %s - flattened=%s. Operator notified via journal.", trip, ok)
            self._reconcile()
            return trip

    def _reconcile(self) -> None:
        """Detect positions closed by the broker (stop/target) and feed the result to Risk."""
        open_syms = {p.symbol for p in self.exec_broker.positions()}
        for sym in list(self.meta):
            if sym in open_syms:
                continue
            m = self.meta.pop(sym)
            pnl = None
            if isinstance(self.exec_broker, PaperBroker):
                closed = [c for c in self.exec_broker.closed if c["symbol"] == sym]
                pnl = closed[-1]["pnl"] if closed else None
            if pnl is None:   # bracket exit: loss iff last stop was on the losing side of entry
                d = 1 if m["side"] == "long" else -1
                pnl = -1.0 if (m["stop"] - m["entry"]) * d < 0 else 1.0
            self.risk.record_close(pnl, utcnow())
            self.journal.log("POSITION_CLOSED", symbol=sym, pnl_or_sign=pnl, meta=m)
        self.risk.save()

    # ---------- decision + execution ----------
    def _decide_and_execute(self, plan: TradePlan, bar_close: datetime) -> dict[str, Any]:
        spec = self.specs[plan.symbol]
        q = self.data_broker.quote(plan.symbol)
        positions = self.exec_broker.positions()
        ctx = MarketContext(now=utcnow(), bar_close_time=bar_close,
                            bid=q.bid if q else None, ask=q.ask if q else None,
                            open_symbols={p.symbol for p in positions}, open_count=len(positions))
        if isinstance(self.exec_broker, PaperBroker):
            self.exec_broker.set_price(plan.symbol, (q.ask if plan.side == "long" else q.bid) if q else plan.entry)
        equity = self.exec_broker.equity()
        dec = self.pipeline.decide(plan, ctx, equity, spec, self.exec_broker.open_risk_cash(self.vpp))
        if not dec.approved:
            return {"status": "rejected", "stage": dec.stage, "reasons": dec.reasons}
        res = self.executor.execute(dec, spec)
        if not res.ok:
            return {"status": "order_failed", "message": res.message}
        self.risk.record_open()
        self.meta[plan.symbol] = {"side": plan.side, "entry": res.fill_price or plan.entry,
                                  "stop": round_to_tick(plan.stop, spec.tick_size),
                                  "init_risk": plan.risk_per_unit, "opened": utcnow().isoformat()}
        self.risk.save()
        return {"status": "executed", "qty": dec.qty, "order_id": res.order_id, "armed": self.armed}

    def _tighten(self, symbol: str, proposed: float, source: str) -> dict[str, Any]:
        pos = next((p for p in self.exec_broker.positions() if p.symbol == symbol), None)
        if pos is None:
            return {"status": "no_position"}
        current = pos.stop if pos.stop is not None else self.meta.get(symbol, {}).get("stop")
        new = tighten_only(pos.side, current, round_to_tick(proposed, self.specs[symbol].tick_size))
        if new is None:
            return {"status": "unchanged", "reason": "would not reduce risk"}
        ok = self.exec_broker.modify_stop(pos, new)
        if ok and symbol in self.meta:
            self.meta[symbol]["stop"] = new
            self.risk.save()
        self.journal.log("STOP_MODIFIED" if ok else "STOP_MODIFY_FAILED", symbol=symbol, old=current,
                         new=new, source=source)
        return {"status": "modified" if ok else "failed", "stop": new}

    def _close(self, symbol: str, why: str) -> dict[str, Any]:
        pos = next((p for p in self.exec_broker.positions() if p.symbol == symbol), None)
        if pos is None:
            return {"status": "no_position"}
        ok = self.exec_broker.close(pos)
        self.journal.log("POSITION_EXIT_SENT" if ok else "POSITION_EXIT_FAILED", symbol=symbol, why=why)
        self._reconcile()
        return {"status": "closed" if ok else "failed"}

    # ---------- webhook ----------
    def handle_signal(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        secret = os.environ.get("SENTINEL_WEBHOOK_SECRET", "")
        if not secret or not hmac.compare_digest(str(payload.get("secret", "")), secret):
            self.journal.log("WEBHOOK_UNAUTHORIZED")
            return 401, {"error": "unauthorized"}
        sid = str(payload.get("id", ""))
        if not sid:
            return 400, {"error": "missing id"}
        with self.lock:
            if sid in self.seen_ids:
                return 200, {"status": "duplicate"}
            self.seen_ids = (self.seen_ids + [sid])[-1000:]
            safe = {k: v for k, v in payload.items() if k != "secret"}
            self.journal.log("WEBHOOK_RECEIVED", payload=safe)

            spec = resolve_symbol(self.specs, str(payload.get("symbol", "")))
            if spec is None:
                return 422, {"error": f"symbol {payload.get('symbol')} not configured"}
            try:
                bar_close = datetime.fromtimestamp(int(payload["bar_time"]) / 1000, tz=timezone.utc)
            except (KeyError, ValueError, TypeError):
                return 422, {"error": "bar_time (ms) required"}
            age = (utcnow() - bar_close).total_seconds()
            if age > self.cfg.get("webhook", {}).get("max_signal_age_sec", 90):
                self.journal.log("WEBHOOK_STALE", id=sid, age_sec=age)
                return 200, {"status": "rejected", "reason": f"stale signal ({age:.0f}s)"}

            if self.guard() or self.risk.state.get("hard_halt") or self.risk.state.get("daily_halt"):
                if payload.get("type") == "entry":
                    return 200, {"status": "rejected", "reason": self.risk.state.get("halt_reason")}

            kind = payload.get("type")
            try:
                if kind == "entry":
                    return 200, self._decide_and_execute(self._plan_from_payload(payload, spec.name, bar_close),
                                                         bar_close)
                if kind == "manage":
                    if isinstance(self.exec_broker, PaperBroker) and "high" in payload:
                        hit = self.exec_broker.on_bar(spec.name, float(payload["high"]), float(payload["low"]),
                                                      float(payload["close"]))
                        if hit:
                            self._reconcile()
                            return 200, {"status": "closed_by_paper_bracket", **hit}
                    return 200, self._tighten(spec.name, float(payload["stop"]), "tradingview")
                if kind == "exit":
                    return 200, self._close(spec.name, payload.get("why", "tradingview exit"))
            except BrokerError as e:
                self.journal.log("BROKER_ERROR", error=str(e), payload=safe)
                return 502, {"error": str(e)}
            return 422, {"error": f"unknown type {kind}"}

    @staticmethod
    def _plan_from_payload(p: dict[str, Any], symbol: str, bar_close: datetime) -> TradePlan:
        def num(k: str) -> float:
            try:
                return float(p[k])
            except (KeyError, TypeError, ValueError):
                return float("nan")
        side = str(p.get("side", "")).lower()
        stop = num("stop")
        return TradePlan(
            symbol=symbol, side=side, signal_time=bar_close.isoformat(),
            source=f"tradingview:{p.get('symbol')}:{p.get('tf')}",
            entry=num("entry"), stop=stop, target=num("target"), atr=num("atr"),
            atr_ratio=num("atr_ratio"), extension_atr=num("extension"),
            reason=str(p.get("reason") or f"TradingView Sentinel {side} trend-pullback"),
            entry_condition="market on receipt of bar-close alert",
            invalidation=f"price trades through {stop}",
            exit_rule="bracket stop/target; TradingView 'manage' alerts tighten stop; 'exit' alert closes",
            known_risks=["alert delivery delay", "fill differs from TradingView close"],
        )

    # ---------- native loop ----------
    def native_tick(self) -> None:
        if not self.data_broker.supports_bars:
            raise SystemExit(f"broker {self.data_broker.name} provides no bars; use signal_source: webhook")
        tfd = timedelta(minutes=self.tf)
        for symbol in self.cfg.get("symbols", []):
            spec = self.specs.get(symbol)
            if spec is None:
                continue
            bars = self.data_broker.bars(symbol, self.tf, self.params.warmup + 60)
            if bars is None or len(bars) < self.params.warmup + 2:
                if self.last_bar.get(symbol) != "NO_DATA":
                    self.journal.log("DATA_BLOCKED", symbol=symbol, bars=0 if bars is None else len(bars))
                    self.last_bar[symbol] = "NO_DATA"
                continue
            last = bars.index[-1]
            if self.last_bar.get(symbol) == last:
                continue
            self.last_bar[symbol] = last
            f = compute_features(bars, self.params)
            i = len(f) - 1
            with self.lock:
                if isinstance(self.exec_broker, PaperBroker):
                    if self.exec_broker.on_bar(symbol, f.high.iat[i], f.low.iat[i], f.close.iat[i]):
                        self._reconcile()
                self._manage_native(symbol, f, i)
                plan = evaluate(f, i, self.params, symbol, (last + tfd).isoformat(), f"{self.data_broker.name}:bars")
                if plan is not None:
                    out = self._decide_and_execute(plan, last + tfd)
                    log.info("%s %s -> %s", symbol, plan.side, out)

    def _manage_native(self, symbol: str, f, i: int) -> None:
        pos = next((p for p in self.exec_broker.positions() if p.symbol == symbol), None)
        m = self.meta.get(symbol)
        if pos is None or m is None:
            return
        opened = datetime.fromisoformat(m["opened"])
        since = f[f.index + timedelta(minutes=self.tf) > opened]
        if since.empty:
            return
        extreme = since.high.max() if pos.side == "long" else since.low.min()
        stop = pos.stop if pos.stop is not None else m["stop"]
        new, exit_now, why = manage(pos.side, pos.entry, stop, m["init_risk"], extreme,
                                    float(f.atr.iat[i]), len(since), self.params)
        if exit_now:
            self._close(symbol, why)
        elif new != stop:
            self._tighten(symbol, new, "native-manage")

    def status(self) -> dict[str, Any]:
        s = self.risk.state
        try:
            equity = self.exec_broker.equity()
        except BrokerError as e:
            equity = f"error: {e}"
        return {
            "mode": "LIVE" if self.armed else "PAPER", "broker": self.data_broker.name,
            "equity": equity, "day_start_equity": s.get("day_start_equity"),
            "peak_equity": s.get("peak_equity"), "kill_switch": {
                "daily_halt": s.get("daily_halt"), "hard_halt": s.get("hard_halt"),
                "reason": s.get("halt_reason")},
            "trades_today": s.get("trades_today"), "consecutive_losses": s.get("consecutive_losses"),
            "cooldown_until": s.get("cooldown_until"),
            "positions": [p.__dict__ for p in self.exec_broker.positions()],
            "funnel": dict(self.pipeline.funnel), "reject_reasons": dict(self.pipeline.reject_reasons),
            "journal_tail": self.journal.tail[-25:],
        }


def make_handler(engine: Engine):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, body: dict[str, Any]) -> None:
            data = json.dumps(body, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # noqa: N802
            if self.path == "/health":
                return self._send(200, {"ok": True})
            if self.path == "/status":
                return self._send(200, engine.status())
            return self._send(404, {"error": "not found"})

        def do_POST(self):  # noqa: N802
            if self.path != "/signal":
                return self._send(404, {"error": "not found"})
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > MAX_BODY:
                return self._send(413, {"error": "bad length"})
            try:
                payload = json.loads(self.rfile.read(n))
            except json.JSONDecodeError:
                return self._send(400, {"error": "invalid json"})
            code, body = engine.handle_signal(payload)
            self._send(code, body)

        def log_message(self, fmt, *args):  # route to logging, never print secrets
            log.info("%s %s", self.address_string(), fmt % args)

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser(description="Sentinel engine")
    ap.add_argument("--config", required=True)
    ap.add_argument("--arm", action="store_true", help="allow live orders (also needs config keys)")
    ap.add_argument("--reset-hard-halt", action="store_true", help="operator reset after max-drawdown halt")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    cfg = load_config(a.config)
    engine = Engine(cfg, arm=a.arm)
    engine.start()
    if a.reset_hard_halt:
        eq = engine.exec_broker.equity()
        engine.risk.reset_hard_halt(eq)
        engine.journal.log("OPERATOR_RESET_HARD_HALT", equity=eq)
        print("Hard halt reset. Drawdown re-based at", eq)
        return

    source = cfg.get("signal_source", "webhook")
    if source == "webhook":
        if not os.environ.get("SENTINEL_WEBHOOK_SECRET"):
            raise SystemExit("Set SENTINEL_WEBHOOK_SECRET before starting the webhook server")
        wh = cfg.get("webhook", {})
        server = ThreadingHTTPServer((wh.get("host", "127.0.0.1"), int(wh.get("port", 8787))), make_handler(engine))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        log.info("Webhook listening on %s:%s", *server.server_address)

    poll = int(cfg.get("poll_seconds", 10))
    while True:
        try:
            engine.guard()
            if source == "native":
                engine.native_tick()
        except BrokerError as e:   # failed call stops this cycle; no retry storm
            engine.journal.log("BROKER_ERROR", error=str(e))
            log.error("Broker error: %s (next attempt in %ss)", e, poll * 6)
            time.sleep(poll * 5)
        time.sleep(poll)


if __name__ == "__main__":
    main()
