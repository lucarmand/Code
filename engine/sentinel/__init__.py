"""Sentinel: a gated, risk-first trading engine.

Pipeline (no stage may approve its own output):
    SCOUT -> ANALYST -> SKEPTIC -> RISK -> EXECUTOR, with LOGGER recording every step.
"""

__version__ = "1.0.0"
