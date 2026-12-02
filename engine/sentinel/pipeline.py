"""The decision cycle: ANALYST plan -> SKEPTIC -> RISK -> approved plan for the EXECUTOR.

Each stage only reads the previous stage's output; no stage can approve its own work.
Every outcome (including rejections) is written to the journal.
"""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from .config import InstrumentSpec
from .gates import MarketContext, skeptic
from .journal import Journal
from .risk import RiskManager
from .strategy import StrategyParams, TradePlan


def _category(reason: str) -> str:
    """Group reasons by their text before the first number, e.g. 'spread', 'stale data'."""
    return re.split(r"\d", reason)[0].strip(" :(['") or reason[:40]


@dataclass
class Decision:
    approved: bool
    stage: str
    reasons: list[str] = field(default_factory=list)
    plan: TradePlan | None = None
    qty: float = 0.0


class Pipeline:
    def __init__(self, risk_cfg: dict[str, Any], news_cfg: dict[str, Any], params: StrategyParams,
                 risk: RiskManager, journal: Journal | None = None):
        self.risk_cfg = risk_cfg
        self.news_cfg = news_cfg or {}
        self.params = params
        self.risk = risk
        self.journal = journal
        self.funnel: Counter[str] = Counter()
        self.reject_reasons: Counter[str] = Counter()

    def _log(self, event: str, **data: Any) -> None:
        if self.journal:
            self.journal.log(event, **data)

    def _reject(self, stage: str, reasons: list[str], plan: TradePlan) -> Decision:
        self.funnel[f"rejected_{stage.lower()}"] += 1
        for r in reasons:
            self.reject_reasons[f"{stage}: {_category(r)}"] += 1
        self._log(f"{stage}_REJECTED", symbol=plan.symbol, side=plan.side, reasons=reasons, plan=plan.to_dict())
        return Decision(False, stage, reasons, plan)

    def decide(self, plan: TradePlan, ctx: MarketContext, equity: float, spec: InstrumentSpec,
               open_risk_cash: float = 0.0) -> Decision:
        self.funnel["signals"] += 1
        self._log("SCOUT_SIGNAL", symbol=plan.symbol, side=plan.side, signal_time=plan.signal_time,
                  source=plan.source)

        missing = plan.missing_fields("analyst")
        if missing:
            self.funnel["blocked"] += 1
            self._log("PLAN_BLOCKED", symbol=plan.symbol, missing=missing, plan=plan.to_dict())
            return Decision(False, "ANALYST", [f"missing {missing}"], plan)
        plan.approvals["analyst"] = True
        self._log("ANALYST_PLAN", plan=plan.to_dict())

        reasons = skeptic(plan, ctx, spec, self.risk_cfg, self.news_cfg, self.params)
        if reasons:
            return self._reject("SKEPTIC", reasons, plan)
        plan.approvals["skeptic"] = True

        self.risk.roll_day(ctx.now, equity)
        reasons = self.risk.can_trade(ctx.now)
        if reasons:
            return self._reject("RISK", reasons, plan)
        qty, notes = self.risk.size(plan, equity, spec, open_risk_cash)
        if qty <= 0:
            return self._reject("RISK", notes, plan)
        plan.max_qty = qty
        plan.approvals["risk"] = True

        missing = plan.missing_fields("executor")
        if missing:
            self.funnel["blocked"] += 1
            self._log("PLAN_BLOCKED", symbol=plan.symbol, missing=missing, plan=plan.to_dict())
            return Decision(False, "EXECUTOR", [f"missing {missing}"], plan)

        self.funnel["approved"] += 1
        self._log("RISK_APPROVED", symbol=plan.symbol, qty=qty, notes=notes, equity=equity)
        return Decision(True, "RISK", notes, plan, qty)
