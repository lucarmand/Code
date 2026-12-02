import copy
import json
import os
import sys
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sentinel.app import Engine  # noqa: E402
from sentinel.backtest import run_backtest, synthetic  # noqa: E402
from sentinel.config import ConfigError, InstrumentSpec, load_config, resolve_symbol, validate  # noqa: E402
from sentinel.gates import MarketContext, in_windows, parse_windows, skeptic  # noqa: E402
from sentinel.indicators import atr, ema  # noqa: E402
from sentinel.journal import Journal, verify  # noqa: E402
from sentinel.pipeline import Pipeline  # noqa: E402
from sentinel.risk import RiskManager, floor_to_step, tighten_only  # noqa: E402
from sentinel.strategy import StrategyParams, TradePlan, manage  # noqa: E402

CFG_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "config", "sentinel.yaml")
NOW = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
EURUSD = InstrumentSpec("EURUSD", 0.00001, 1.0, 0.01, 0.01, 5.0, 7.0, assumed_spread_ticks=8)


@pytest.fixture
def cfg(tmp_path):
    c = load_config(CFG_PATH)
    c = copy.deepcopy(c)
    c["journal_path"] = str(tmp_path / "journal.jsonl")
    c["state_path"] = str(tmp_path / "state.json")
    c["risk"]["trading_hours_utc"] = ["00:00-23:59:59"]
    return c


def make_plan(**kw):
    base = dict(symbol="EURUSD", side="long", signal_time=NOW.isoformat(), source="test", entry=1.1000,
                stop=1.0980, target=1.1040, atr=0.0015, atr_ratio=1.0, extension_atr=0.3, reason="r",
                entry_condition="e", invalidation="i", exit_rule="x")
    base.update(kw)
    return TradePlan(**base)


# ---------------- config ----------------
def test_config_missing_limit_is_error(cfg):
    del cfg["risk"]["max_daily_loss_pct"]
    with pytest.raises(ConfigError, match="max_daily_loss_pct"):
        validate(cfg)


def test_resolve_tradingview_symbols(cfg):
    from sentinel.config import instrument_specs
    specs = instrument_specs(cfg)
    assert resolve_symbol(specs, "CME_MINI:MES1!").name == "MES"
    assert resolve_symbol(specs, "OANDA:EURUSD").name == "EURUSD"
    assert resolve_symbol(specs, "BTCUSD") is None


# ---------------- indicators ----------------
def test_ema_seeded_with_sma():
    s = pd.Series(np.arange(1, 11, dtype=float))
    e = ema(s, 3)
    assert np.isnan(e.iloc[1]) and e.iloc[2] == pytest.approx(2.0)
    assert e.iloc[3] == pytest.approx(0.5 * 4 + 0.5 * 2.0)


def test_atr_constant_range():
    df = pd.DataFrame({"open": [1.0] * 50, "high": [1.5] * 50, "low": [0.5] * 50, "close": [1.0] * 50})
    assert atr(df, 14).iloc[-1] == pytest.approx(1.0)


# ---------------- risk ----------------
def test_floor_to_step_never_rounds_up():
    assert floor_to_step(0.239999, 0.01) == 0.23
    assert floor_to_step(2.9999, 1) == 2


def test_size_respects_risk_and_min_lot(cfg):
    rm = RiskManager(cfg["risk"])
    rm.roll_day(NOW, 10_000)
    plan = make_plan(cost_per_lot=16.0)
    qty, _ = rm.size(plan, 10_000, EURUSD)
    loss = qty * (plan.risk_per_unit * EURUSD.value_per_price + 16.0)
    assert qty == 0.23 and loss <= 50.0
    tiny = RiskManager(cfg["risk"])
    tiny.roll_day(NOW, 100)
    assert tiny.size(plan, 100, EURUSD)[0] == 0.0   # would need rounding UP -> refused


def test_daily_kill_switch_and_reset_next_day(cfg):
    rm = RiskManager(cfg["risk"])
    rm.check(10_000, NOW)
    assert rm.check(9_790, NOW) == "DAILY_LOSS_LIMIT"
    assert any("KILL SWITCH" in r for r in rm.can_trade(NOW))
    assert rm.check(9_780, NOW) is None                      # trips once
    tomorrow = NOW + timedelta(days=1)
    rm.check(9_790, tomorrow)
    assert rm.can_trade(tomorrow) == []


def test_drawdown_hard_halt_persists(cfg, tmp_path):
    path = str(tmp_path / "s.json")
    rm = RiskManager(cfg["risk"], path)
    rm.check(10_000, NOW)
    rm.check(10_500, NOW + timedelta(days=1))                # new peak (trailing)
    assert rm.check(9_860, NOW + timedelta(days=2)) == "MAX_DRAWDOWN"
    rm2 = RiskManager(cfg["risk"], path)                     # survives restart
    rm2.check(9_900, NOW + timedelta(days=3))
    assert any("hard" in r for r in rm2.can_trade(NOW + timedelta(days=3)))


def test_cooldown_after_consecutive_losses(cfg):
    rm = RiskManager(cfg["risk"], timeframe_minutes=15)
    rm.roll_day(NOW, 10_000)
    for _ in range(3):
        rm.record_close(-10, NOW)
    assert any("cooldown" in r for r in rm.can_trade(NOW + timedelta(minutes=30)))
    assert rm.can_trade(NOW + timedelta(minutes=15 * 8 + 1)) == []


def test_tighten_only():
    assert tighten_only("long", 1.0, 1.1) == 1.1
    assert tighten_only("long", 1.0, 0.9) is None
    assert tighten_only("short", 1.0, 0.9) == 0.9
    assert tighten_only("short", 1.0, 1.1) is None


def test_manage_breakeven_and_trail():
    p = StrategyParams()
    stop, ex, _ = manage("long", 1.0, 0.99, 0.01, 1.011, 0.004, 3, p)
    assert stop == 1.0 and not ex                            # breakeven at 1R
    stop, _, _ = manage("long", 1.0, 1.0, 0.01, 1.03, 0.004, 5, p)
    assert stop == pytest.approx(1.03 - 2.5 * 0.004)          # trail after 1.5R
    assert manage("long", 1.0, 0.99, 0.01, 1.0, 0.004, 40, p)[1]   # time exit


# ---------------- skeptic / pipeline ----------------
def test_skeptic_rejects_stale_and_session(cfg):
    plan = make_plan()
    ctx = MarketContext(now=NOW, bar_close_time=NOW - timedelta(minutes=10))
    r = skeptic(plan, ctx, EURUSD, cfg["risk"], {}, StrategyParams())
    assert any("stale" in x for x in r)
    assert in_windows(datetime(2026, 1, 1, 23, 30, tzinfo=timezone.utc), parse_windows(["22:00-02:00"]))
    assert not in_windows(datetime(2026, 1, 1, 3, 0, tzinfo=timezone.utc), parse_windows(["22:00-02:00"]))


def test_pipeline_blocks_incomplete_plan(cfg):
    rm = RiskManager(cfg["risk"])
    pipe = Pipeline(cfg["risk"], {}, StrategyParams(), rm)
    dec = pipe.decide(make_plan(invalidation=""), MarketContext(NOW, NOW), 10_000, EURUSD)
    assert not dec.approved and dec.stage == "ANALYST"
    dec = pipe.decide(make_plan(stop=1.1010), MarketContext(NOW, NOW), 10_000, EURUSD)
    assert not dec.approved                                     # stop on the wrong side


def test_pipeline_approves_good_plan(cfg):
    rm = RiskManager(cfg["risk"])
    pipe = Pipeline(cfg["risk"], {}, StrategyParams(), rm)
    dec = pipe.decide(make_plan(), MarketContext(NOW, NOW), 10_000, EURUSD)
    assert dec.approved and dec.qty > 0 and all(dec.plan.approvals.values())


# ---------------- journal ----------------
def test_journal_tamper_detected(tmp_path):
    path = str(tmp_path / "j.jsonl")
    j = Journal(path)
    for k in range(5):
        j.log("EVENT", k=k)
    assert verify(path)[0]
    lines = open(path).read().splitlines()
    rec = json.loads(lines[2])
    rec["data"]["k"] = 99
    lines[2] = json.dumps(rec)
    open(path, "w").write("\n".join(lines) + "\n")
    assert not verify(path)[0]
    Journal(path)   # reopening must not crash


# ---------------- backtest ----------------
def test_backtest_losses_bounded_by_risk(cfg):
    df = synthetic(12_000, seed=3)
    res = run_backtest(df, EURUSD, StrategyParams.from_dict(cfg["strategy"]), cfg["risk"])
    assert res.metrics["trades"] > 10
    worst = res.trades.pnl.min()
    assert worst > -10_000 * 0.005 * 1.6     # one trade never loses far more than 0.5% (gaps/slippage allowed)
    assert res.funnel["signals"] >= res.funnel["approved"] >= res.metrics["trades"]


# ---------------- webhook engine (paper) ----------------
def _payload(**kw):
    p = {"secret": "s3cret", "id": "a1", "type": "entry", "symbol": "OANDA:EURUSD", "side": "long",
         "entry": 1.1, "stop": 1.098, "target": 1.104, "atr": 0.0015, "atr_ratio": 1.0, "extension": 0.3,
         "bar_time": int(datetime.now(timezone.utc).timestamp() * 1000), "tf": "15"}
    p.update(kw)
    return p


def test_webhook_flow_paper(cfg, monkeypatch):
    monkeypatch.setenv("SENTINEL_WEBHOOK_SECRET", "s3cret")
    eng = Engine(cfg)
    eng.start()
    assert eng.handle_signal(_payload(secret="nope"))[0] == 401
    old = int((datetime.now(timezone.utc) - timedelta(minutes=10)).timestamp() * 1000)
    assert eng.handle_signal(_payload(id="old", bar_time=old))[1]["status"] == "rejected"

    code, body = eng.handle_signal(_payload())
    assert code == 200 and body["status"] == "executed" and body["armed"] is False
    assert eng.handle_signal(_payload())[1]["status"] == "duplicate"
    # cannot open a second position on the same symbol
    assert eng.handle_signal(_payload(id="a2"))[1]["status"] == "rejected"
    # manage: tighten only
    assert eng.handle_signal(_payload(id="m1", type="manage", stop=1.099, high=1.101, low=1.0995,
                                      close=1.1005))[1]["status"] == "modified"
    assert eng.handle_signal(_payload(id="m2", type="manage", stop=1.097, high=1.101, low=1.0995,
                                      close=1.1005))[1]["status"] == "unchanged"
    assert eng.handle_signal(_payload(id="x1", type="exit"))[1]["status"] == "closed"
    ok, _ = verify(cfg["journal_path"])
    assert ok
    assert "s3cret" not in open(cfg["journal_path"]).read()


def test_arm_requires_config_keys(cfg):
    with pytest.raises(SystemExit):
        Engine(cfg, arm=True)
