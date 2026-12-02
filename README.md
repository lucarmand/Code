# Sentinel

A gated, risk-first trading system for **MT5, TradingView, Tradovate and TradeLocker**. One trend-pullback
strategy, one rulebook, and six roles that can't approve their own work:

**SCOUT → ANALYST → SKEPTIC → RISK → EXECUTOR**, with **LOGGER** recording every step in a tamper-evident journal.

> Nothing here is a promise of profit. Sentinel starts in paper/signal-only mode and assumes it has no edge
> until your own data shows one. Follow the validation protocol in [`docs/SPEC.md` §9](docs/SPEC.md#9-validation-protocol-do-not-skip).

```
config/sentinel.yaml          operator config: every limit explicit, secrets via env only
mt5/SentinelEA.mq5            native MT5 Expert Advisor (signals, risk, kill switch, journal, panel)
tradingview/Sentinel.pine     Pine v6 strategy + webhook alerts + on-chart dashboard
engine/sentinel/              Python engine: webhook receiver, native loop, risk, brokers, backtester
  brokers/tradovate.py        Tradovate REST (futures) adapter
  brokers/tradelocker.py      TradeLocker adapter
tools/verify_mt5_journal.py   verify the MT5 journal hash chain
docs/SPEC.md                  full design / build / deployment spec + dashboard design brief
```

## Quick start

```bash
cd engine
pip install -r requirements.txt
pytest                                                   # 18 tests

# Backtest on your data (CSV: time,open,high,low,close in BID prices; MT5 exports work)
python -m sentinel.backtest --config ../config/sentinel.yaml --symbol EURUSD \
       --csv path/to/EURUSD_M15.csv --tz-offset-hours 2 --folds 4

# Paper engine receiving TradingView webhooks
export SENTINEL_WEBHOOK_SECRET=change-me-long-random
python -m sentinel.app --config ../config/sentinel.yaml
curl localhost:8787/status
```

**Get real data:** run `mt5/ExportBars.mq5` (MT5 script) to export your broker's M15 history, then backtest it.
**MT5:** copy `mt5/SentinelEA.mq5` to `MQL5/Experts/`, compile, attach (starts signal-only).
**TradingView:** paste `tradingview/Sentinel.pine` into the Pine editor, add to chart, create an
alert on "alert() function calls only" pointing at your engine's `/signal` URL.
**Tradovate / TradeLocker:** set `broker:` in the config and credentials in env vars, then smoke-test on demo.

Live trading needs all three: `mode: live`, `allow_live: true`, and `--arm`.
