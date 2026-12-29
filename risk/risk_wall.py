"""Risk wall: the only code that chooses a size. Plain Python, no model output, every entry checked.

Exits are never checked here: reducing risk is always allowed. Limits are constants, and agents may
not edit this file (scripts/guard_sandbox.py).
"""
from __future__ import annotations

import math
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from kernel.circuit_breaker import State, Verdict, capped_position_fraction

RISK_PER_TRADE = 0.005    # of equity, lost if the stop is hit
MAX_POSITIONS = 3
CLUSTER_RISK = 0.01       # combined risk of markets that move together
MAX_POSITION_FRAC = 0.10  # notional / equity
MAX_GROSS_FRAC = 0.30
STOP_ATR = 2.0
ATR_BARS = 14
STOP_NAME = "STOP.flag"

# Crypto moves together, so any symbol not listed here shares one cluster.
CLUSTERS: dict[str, str] = {}
DEFAULT_CLUSTER = "crypto"


@dataclass(frozen=True)
class Signal:
    idea_id: str
    symbol: str
    side: str       # "buy" or "sell"
    price: float
    atr: float
    win_p: float    # from the holdout
    payoff: float


@dataclass(frozen=True)
class OpenRisk:
    """An open position or a resting entry."""
    idea_id: str
    symbol: str
    notional: float
    risk: float     # loss at the stop, in account currency


@dataclass(frozen=True)
class Decision:
    qty: float
    stop_px: float
    reasons: tuple[str, ...]

    @property
    def approved(self) -> bool:
        return not self.reasons and self.qty > 0


def stop_requested(desk_dir: str | Path) -> bool:
    """True if STOP.flag exists, or if that cannot be determined."""
    try:
        os.lstat(Path(desk_dir) / STOP_NAME)
    except FileNotFoundError:
        return False
    except OSError:
        pass
    return True


def atr(candles: Sequence) -> float:
    """Average true range over the last 14 candles; NaN if there are too few."""
    recent = list(candles)[-ATR_BARS - 1:]
    if len(recent) <= ATR_BARS:
        return math.nan
    return sum(max(c.high, p.close) - min(c.low, p.close) for p, c in zip(recent, recent[1:])) / ATR_BARS


def check_entry(s: Signal, equity: float, open_risk: Sequence[OpenRisk], verdict: Verdict, stopped: bool) -> Decision:
    if not all(math.isfinite(x) and x > 0 for x in (s.price, s.atr, equity)) or s.side not in ("buy", "sell"):
        return Decision(0.0, 0.0, ("missing or bad data",))
    distance = STOP_ATR * s.atr
    stop_px = s.price - distance if s.side == "buy" else s.price + distance
    stop_frac = distance / s.price

    reasons = []
    if stopped:
        reasons.append(f"{STOP_NAME} is set")
    if not verdict.allow_new_risk:
        reasons.append(f"breaker is {verdict.state.name}")
    if stop_px <= 0 or stop_frac > 1:
        reasons.append("no valid stop: volatility too high for the price")
    if len(open_risk) >= MAX_POSITIONS:
        reasons.append(f"already {len(open_risk)} positions, limit {MAX_POSITIONS}")
    if any(o.idea_id == s.idea_id and o.symbol == s.symbol for o in open_risk):
        reasons.append("this idea already has a position or order here")
    cluster = CLUSTERS.get(s.symbol, DEFAULT_CLUSTER)
    used = sum(o.risk for o in open_risk if CLUSTERS.get(o.symbol, DEFAULT_CLUSTER) == cluster) / equity
    if used >= CLUSTER_RISK - 1e-9:
        reasons.append(f"cluster {cluster} already risks {used:.2%}, limit {CLUSTER_RISK:.0%}")
    gross = sum(o.notional for o in open_risk) / equity
    if gross >= MAX_GROSS_FRAC - 1e-9:
        reasons.append(f"gross exposure {gross:.0%}, limit {MAX_GROSS_FRAC:.0%}")
    if reasons:
        return Decision(0.0, stop_px, tuple(reasons))

    kelly = capped_position_fraction(s.win_p, s.payoff, stop_frac, State.GREEN)
    if kelly <= 0:
        return Decision(0.0, stop_px, ("no positive Kelly size",))
    # The breaker scales the per-trade caps; what is left of the shared limits then applies as is.
    fraction = min(kelly, RISK_PER_TRADE / stop_frac, MAX_POSITION_FRAC) * verdict.size_multiplier
    fraction = min(fraction, (CLUSTER_RISK - used) / stop_frac, MAX_GROSS_FRAC - gross)
    return Decision(fraction * equity / s.price, stop_px, ())
