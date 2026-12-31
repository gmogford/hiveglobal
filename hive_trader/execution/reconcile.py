"""Position reconciliation: compare local risk_state.json vs venue-reported positions.

Used by scripts/reconcile.py for the G5 gate check.
Fail-closed: missing or unreadable risk_state.json raises immediately.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

TOLERANCE = 0.0001  # fractional qty; rounding noise below this is not a diff


@dataclass
class PositionDiff:
    symbol: str
    local_qty: float
    venue_qty: float
    abs_diff: float


class PositionReconciler:

    def load_local_positions(self, risk_state_path: Path) -> dict[str, float]:
        """Read positions from risk_state.json. Raises FileNotFoundError if missing."""
        if not risk_state_path.exists():
            raise FileNotFoundError(f"risk_state.json not found: {risk_state_path}")
        raw = json.loads(risk_state_path.read_text())
        positions: dict[str, float] = {}
        for symbol, pos in raw.get("positions", {}).items():
            qty = float(pos.get("qty", 0)) if isinstance(pos, dict) else float(pos)
            positions[symbol] = qty
        return positions

    def reconcile(
        self, local: dict[str, float], venue: dict[str, float]
    ) -> list[PositionDiff]:
        """Return diffs where abs(local - venue) > TOLERANCE.

        Symbols present on one side only are treated as 0 on the absent side.
        """
        all_symbols = set(local) | set(venue)
        diffs = []
        for sym in sorted(all_symbols):
            lq = local.get(sym, 0.0)
            vq = venue.get(sym, 0.0)
            diff = abs(lq - vq)
            if diff > TOLERANCE:
                diffs.append(PositionDiff(symbol=sym, local_qty=lq, venue_qty=vq, abs_diff=diff))
        return diffs
