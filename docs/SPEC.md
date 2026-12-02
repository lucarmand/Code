# SENTINEL — Design, Build & Deployment Spec

*A gated, risk-first, single-operator trading system for MT5, TradingView, Tradovate and TradeLocker.*

> **Read this first.** No strategy can be guaranteed profitable, and this one hasn't been proven on real
> data yet. The posts that inspired it ("$65 → $4,380 overnight, 121 trades, I didn't sign off on one")
> show no verifiable account statement, and the setup they describe (meme-coin sniping with no exit rules)
> is the kind that blows up small accounts. Sentinel is built the other way round: it **assumes it has no
> edge until the data shows one**, and its first job is to stop a bad trade before it happens. The
> validation protocol in §9 is part of the product, not optional homework.

---

## 1. What it is

One strategy and one rulebook, implemented natively on each platform:

| Platform | Where the logic runs | File |
|---|---|---|
| **MetaTrader 5** | Fully native EA: signals, risk, execution, management, journal, panel | `mt5/SentinelEA.mq5` |
| **TradingView** | Pine v6 strategy: signals, backtest, on-chart dashboard, webhook alerts | `tradingview/Sentinel.pine` |
| **Tradovate** (futures) | TradingView alerts → **Sentinel engine** (re-checks everything) → Tradovate REST | `engine/sentinel/brokers/tradovate.py` |
| **TradeLocker** (FX/CFD, prop firms) | Either native (engine pulls bars) or TradingView alerts → engine → TradeLocker API | `engine/sentinel/brokers/tradelocker.py` |

**TradingView never places orders directly.** It is a signal source. The engine owns risk and has a veto.
A TradingView alert that is stale, duplicated, unauthenticated, or that breaks a risk rule is rejected and
logged.

```
                    ┌──────────── TradingView (Pine) ─────────────┐
                    │ SCOUT → ANALYST → SKEPTIC → RISK (pre-check) │
                    └───────────────┬──────────────────────────────┘
                                    │ HTTPS webhook (JSON + secret)
┌───────────────────────────────────▼──────────────────────────────────────────┐
│ SENTINEL ENGINE (Python)                                                     │
│  auth → dedupe → staleness → ANALYST(plan complete?) → SKEPTIC → RISK → EXECUTOR │
│  watchdog: kill switch every loop · LOGGER: hash-chained journal             │
└───────────────┬──────────────────────────────┬───────────────────────────────┘
                │                              │
         Tradovate REST                 TradeLocker API          MT5: the EA does all of this itself
```

## 2. The six roles (from the "trading desk" prompt, turned into code)

You don't need six LLM agents. You need six **separated responsibilities** that can't approve their own
work. Here each one is a deterministic stage:

| Role | Responsibility | Stop condition | Code |
|---|---|---|---|
| **SCOUT** | Detect the setup on a *closed* bar. Never sizes or trades. | No setup → nothing happens | `strategy.scout`, EA `Scout()` |
| **ANALYST** | Write the full trade plan: entry, stop, target, invalidation, exit logic, evidence against | Any field missing → **BLOCKED** | `strategy.analyst`, `TradePlan.missing_fields` |
| **SKEPTIC** | Try to reject: stale data, session, news, volatility regime, chasing, spread, net R:R after costs, existing exposure | Any reason → **REJECTED** | `gates.skeptic`, EA SKEPTIC block |
| **RISK** | Size from equity and hard limits. Can reduce or block, never increase | Kill switch, daily cap, cooldown, size < min lot → **REJECTED** | `risk.RiskManager`, EA RISK block |
| **EXECUTOR** | Send exactly the approved plan (asset, side, size, stop, target). Refuses without all three approvals | Not armed → signal-only. Broker error → stop, no retry loop | `executor.Executor`, EA EXECUTOR block |
| **LOGGER** | Record every signal, rejection, approval, order, modification and close in a hash chain | Tamper → verification fails | `journal.Journal`, EA `Log()` |

## 3. Strategy rules (identical on all platforms)

**Type:** trend-pullback continuation. **Default timeframe:** M15 (works M5–H1). **Markets:** liquid FX
majors, index futures (MES/ES/MNQ/NQ), gold. Avoid illiquid or exotic instruments.

### 3.1 Long setup (shorts are the mirror image), evaluated on bar close
1. **Trend:** `close > EMA200`, `EMA50 > EMA200`, `EMA200 > EMA200[10]` (rising).
2. **Strength:** `ADX(14, Wilder) ≥ 20`.
3. **Pullback:** in the previous 5 bars at least one `low ≤ EMA20` (value tagged) and every `close > EMA50` (shallow pullback, trend intact).
4. **Trigger:** `close > high[1]`, `close > EMA20`, `close > open`.

### 3.2 Trade plan (Analyst)
| Field | Rule |
|---|---|
| Entry | Market at next bar open (reference = signal close) |
| Stop | `lowest low of last 6 bars − 0.25 × ATR`, but at least `0.75 × ATR` from entry |
| Target | `entry + 2.0 × R` (R = stop distance) |
| Breakeven | Stop → entry once max favorable excursion ≥ 1.0 R |
| Trail | After 1.5 R: chandelier `highest high since entry − 2.5 × ATR` |
| Time exit | Close after 40 bars in trade |
| Invalidation | Price trades through the stop |
| Evidence against | ADX falling, late entry (> 1 ATR from EMA20), volatility thin/elevated, wide stop |

Management runs **on bar close** and applies from the next bar, and stops **only tighten**.

### 3.3 Skeptic vetoes
| Veto | Default |
|---|---|
| Data older than | 120 s |
| Outside session (UTC) | 07:00–16:30 (London + NY overlap) |
| High-impact news (MT5 calendar / config list) | ±15 min |
| ATR / SMA(ATR,100) outside | [0.6, 2.5] |
| Stop wider than | 3.0 ATR |
| Entry farther from EMA20 than | 1.5 ATR (chasing) |
| Spread larger than | 10 % of stop |
| Net reward:risk after spread + slippage + commission below | 1.5 |
| Already in this symbol / open positions ≥ | 1 / 2 |

## 4. Risk model

| Limit | Default | Behaviour |
|---|---|---|
| Risk per trade | 0.5 % equity | Size = budget ÷ (stop distance × value per point + costs), **floored** to lot step |
| Remaining room | — | Budget is capped at 90 % of the distance to the nearer of the daily/drawdown floor, minus open risk, so **a full stop-out can never breach a limit** |
| Max daily loss | 2 % from day-start equity | **Kill switch**: flatten all, halt until the next trading day (reset 22:00 UTC) |
| Max drawdown | 6 % (trailing from equity high, or static) | **Kill switch**: flatten all, halt until the operator resets |
| Trades per day | 4 | Then stop |
| Consecutive losses | 3 | Cooldown 8 bars |
| Size below min lot | — | Reject. Never round up |

**Prop-firm presets** (set your firm's numbers, then keep a buffer):
- FTMO-style 2-step: daily 5 % → set **4 %**; max 10 % static → set **8 %**, `drawdown_mode: static`.
- Futures eval (Apex/Topstep-style trailing threshold): convert the dollar threshold to %, set
  `drawdown_mode: trailing`, `max_daily_loss_pct` to **≤ 60 %** of the firm's daily limit, and flatten before the session close.

## 5. Kill-switch procedure

1. **Trigger:** equity ≤ daily floor or drawdown floor (checked every tick on MT5 and every loop in the engine).
2. **Actions, in order:** set halt flag (persisted) → close every position with this magic/account → journal `KILL_SWITCH` + `FLATTEN_ALL` → MT5 `Alert` + push notification.
3. **While halted:** every entry is rejected at the RISK stage. Any instance that sees the shared flag also flattens.
4. **Reset:** daily → automatic at the next trading day. Drawdown → operator only: MT5 input `InpResetHardHalt=true`
   (one load), engine `python -m sentinel.app --config … --reset-hard-halt`. Both re-base the drawdown at current equity and are journaled.
5. **Manual emergency stop:** MT5 — disable Algo Trading (button) and close positions; engine — stop the process (`Ctrl-C`) then flatten at the broker. Brackets stay at the broker, so positions are protected even if the engine dies.

## 6. Journal format

**Engine** (`data/journal.jsonl`): one JSON object per line
`{seq, ts, event, data, prev, hash}` with `hash = sha256(prev + "|" + canonical_json({seq,ts,event,data}))`.
Events: `ENGINE_START, WEBHOOK_RECEIVED, SCOUT_SIGNAL, ANALYST_PLAN, PLAN_BLOCKED, SKEPTIC_REJECTED, RISK_REJECTED,
RISK_APPROVED, ORDER_SENT, ORDER_FAILED, STOP_MODIFIED, POSITION_EXIT_SENT, POSITION_CLOSED, KILL_SWITCH,
FLATTEN_ALL, BROKER_ERROR, OPERATOR_RESET_HARD_HALT`. Verify: `python -m sentinel.verify data/journal.jsonl`.

**MT5** (`MQL5/Files/Sentinel/journal_<SYMBOL>_<MAGIC>.csv`):
`time,symbol,stage,decision,side,entry,stop,target,lots,detail,prev_hash,hash`.
Verify: `python tools/verify_mt5_journal.py journal_EURUSD_26120201.csv`.

Secrets are never written to the journal.

## 7. Dashboard spec (for the designer)

Built today: MT5 on-chart panel (`Comment`), Pine on-chart table, engine `GET /status` JSON. The page below
reads `/status` (poll every 5 s).

**Layout (desktop 12-col; mobile stacks in this order):**
1. **Status bar:** mode pill (`PAPER` grey / `LIVE` red outline), broker, connection dot, clock (UTC), kill-switch state pill (`OFF` green / `DAILY HALT` amber / `HARD HALT` red, with reason on hover).
2. **Risk meters (3 cards):** Day P/L vs daily limit (bar fills toward the limit, red at 80 %); Drawdown vs max (same); Trades today `n / max` with losing-streak dots.
3. **Decision funnel:** horizontal funnel `Signals → Analyst OK → Skeptic passed → Risk approved → Traded` with counts, plus a ranked list of rejection reasons (from `reject_reasons`). This is the most important view: it shows *why* the system is not trading.
4. **Open positions table:** symbol, side, qty, entry, stop (with "moved to BE/trailing" tag), target, R now, bars in trade.
5. **Journal tail:** last 25 events, monospace, colour-coded by stage (Scout blue, Skeptic amber, Risk violet, Executor green, Kill red), click to expand JSON, "chain verified ✓" badge.
6. **Operator actions:** buttons are read-only links to docs (*how to flatten*, *how to reset*). The page never sends orders.

**Tokens:** dark surface `#0b1220`, panel `#111a2e`, text `#e6edf7`, muted `#8a97ad`, green `#22c55e`, amber `#f59e0b`, red `#ef4444`, violet `#8b5cf6`, blue `#3b82f6`. Mono font for numbers. All state readable without colour (icons + labels).

## 8. Implementation details per platform

### 8.1 MT5
- Compile `SentinelEA.mq5` in MetaEditor (F7), attach to **one chart per symbol** (any chart TF; signal TF is `InpTF`).
- Starts **signal-only**. To trade: `InpArmTrading=true`, enable *Algo Trading*. A **real** account also needs `InpAllowRealAccount=true`.
- Account-wide state (day start, peak, halts, trades today) lives in terminal Global Variables shared by every chart with the same magic, so all instances obey one kill switch.
- ATR is computed with Wilder smoothing in code (MT5's `iATR` uses SMA) and ADX uses `iADXWilder` to match TradingView.
- News filter uses the built-in economic calendar (live only, since the Strategy Tester has no calendar).
- Strategy Tester: *Every tick based on real ticks*, real spread, include commission. Run per symbol.

### 8.2 TradingView
- Add `Sentinel.pine` → Strategy Tester for backtests. Set *Properties → Commission/Slippage* to match your broker, along with the `Commission` and `Assumed spread` inputs.
- **Forex:** set `Qty step` to 1000 (units). **Futures:** use continuous contract (`MES1!`) and `Qty step` 1.
- Alerts: one alert per chart, condition *alert() function calls only*, Webhook URL = engine `/signal`. Alerts are sent on bar close: `entry`, `manage` (each bar in a trade; carries the new stop), `exit` (time exit).

### 8.3 Engine (Tradovate / TradeLocker)
- Python ≥ 3.10. `pip install -r engine/requirements.txt` (+ `tradelocker` for TradeLocker).
- Secrets via environment only: `SENTINEL_WEBHOOK_SECRET`, `TRADOVATE_*`, `TRADELOCKER_*`.
- TradingView only posts to ports 80/443, so run the engine on `127.0.0.1:8787` behind a TLS reverse proxy (Caddy/nginx) on a small VPS. Don't expose the raw port.
- **Three keys for live:** `mode: live`, `allow_live: true`, and `--arm` on the command line. Missing any → paper broker, with real data/quotes.
- Tradovate: the engine uses `placeOSO` brackets (stop + limit attached to the entry) and `modifyorder` on the stop leg. Tradovate's REST has no quote endpoint, so the spread comes from `assumed_spread_ticks` and that assumption is written into the plan's *evidence against*.
- TradeLocker: market order with absolute SL/TP; `modify_position` for stop changes; native mode polls closed bars from the broker.
- **Before live:** smoke-test every adapter call on the broker's demo (login, equity, place, modify, close, flatten). The adapters follow the public API docs but have not been run against a live account from this repo.

## 9. Validation protocol (do not skip)

| Gate | Pass criteria |
|---|---|
| 1. Unit tests | `cd engine && pytest` all green |
| 2. Backtest, ≥ 3 years real data per symbol, real costs | Profit factor ≥ 1.3, expectancy ≥ 0.15 R, ≥ 200 trades, max DD ≤ ½ of your limit |
| 3. Walk-forward (`--folds 4+`) | Positive expectancy in ≥ 3 of 4 folds, **same parameters** |
| 4. Monte Carlo (built in) | 99th-percentile drawdown (in R × risk %) < max drawdown limit |
| 5. Cross-platform parity | Same month on MT5 tester, TradingView and Python: trade count within ±10 %, same direction on matched signals |
| 6. Paper / demo forward test | ≥ 30 trading days or ≥ 40 trades, results inside the backtest's 90 % band, zero unexplained journal events |
| 7. Live, small | Minimum size for 4 weeks, then step risk up 0.25 % at a time |

**Optimisation rule:** change one parameter at a time, only on in-sample data, and keep a parameter only if neighbouring values also work (a plateau, not a spike). Never tune on the walk-forward folds.

Results on the built-in synthetic data generator only test the plumbing. They say nothing about real profitability.

## 10. Operator checklist

- [ ] Config filled: every risk value set deliberately (none inferred), instrument tick size/value checked against the broker's contract specs
- [ ] Futures contract month correct (`broker_symbol`), roll date in calendar
- [ ] Validation gates 1–6 passed and archived (`backtest_out/report.json`)
- [ ] Dedicated trading account, minimum permissions; API keys in env only
- [ ] Webhook secret set in both Pine input and engine env; TLS proxy in front
- [ ] News dates loaded (engine) / calendar filter on (MT5)
- [ ] Kill switch tested on demo: force a small daily limit, confirm flatten + halt + journal
- [ ] `python -m sentinel.verify` passes on the demo journal
- [ ] Armed deliberately (three keys / `InpArmTrading` + `InpAllowRealAccount`)
- [ ] Daily: check `/status` or the MT5 panel; weekly: verify journal, compare live vs backtest band
