"""Finalist universe. Research + rationale: docs/research/FINALISTS_2026-09-24.md.

`allowed_directions` is enforced in CODE (policy.py). The `context` line is the only
thesis text Jev sees; it is short on purpose (Jev is documented to be distracted by
large irrelevant state). Catalyst dates are enforced as code-side blackout windows.
"""
from __future__ import annotations

from dataclasses import dataclass, field

DAY = 86_400_000


@dataclass(frozen=True)
class Finalist:
    symbol: str                                  # internal id, also the Jev question prefix
    venue_symbol: str                            # perp symbol on execution venue [CONFIRM per venue]
    allowed_directions: tuple[str, ...]
    context: str                                 # <= ~40 words, shown to Jev
    blackouts: tuple[tuple[int, int], ...] = field(default_factory=tuple)  # (start_ms, end_ms): no NEW entries
    max_position_frac: float | None = None       # tighter per-name cap than the global one (never looser)


def _ts(y: int, m: int, d: int) -> int:
    import datetime as _dt
    return int(_dt.datetime(y, m, d, tzinfo=_dt.timezone.utc).timestamp() * 1000)


FINALISTS: tuple[Finalist, ...] = (
    Finalist(
        symbol="BTC",
        venue_symbol="BTC",          # Hyperliquid coin identifier (no -PERP suffix)
        allowed_directions=("long", "short"),
        context=("Global benchmark; spot ETFs live Jan 2024; fixed 21M supply; "
                 "highest liquidity on Hyperliquid perps. High-beta to macro risk."),
    ),
    Finalist(
        symbol="SOL",
        venue_symbol="SOL",          # Hyperliquid coin identifier
        allowed_directions=("long", "short"),
        context=("L1; spot ETFs live; Alpenglow consensus upgrade targeted around Oct 2026 "
                 "(date not confirmed). High beta to BTC."),
    ),
)

BY_SYMBOL = {f.symbol: f for f in FINALISTS}
