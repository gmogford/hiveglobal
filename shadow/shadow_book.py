"""Loop 2: shadow maker book on live public trades, plus the pod allocator. No order leaves this file.

A resting buy at L fills only when a later trade prints strictly BELOW L (a sell: strictly above).
A print at L proves nothing: we would have been somewhere in the queue. Fills are at L, limited to
the printed size, and pay the maker fee.
"""
from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from statistics import fmean

from kernel.circuit_breaker import SIZE_MULTIPLIER, State

WINDOW_MS = 30 * 86_400_000
MIN_ROUND_TRIPS = 30
MAX_POD_WEIGHT = 0.40
_DUST = 1e-9


@dataclass
class ShadowOrder:
    order_id: int
    pod: str
    symbol: str
    side: str          # "buy" or "sell"
    limit_px: float
    remaining: float
    live_from_ms: int  # placed + latency


@dataclass(frozen=True)
class ShadowFill:
    order_id: int
    pod: str
    symbol: str
    side: str
    px: float
    qty: float
    fee: float
    ts_ms: int


@dataclass(frozen=True)
class RoundTrip:
    """A position from flat back to flat."""
    pod: str
    symbol: str
    closed_ms: int
    net_return: float  # P&L after fees / notional traded to open


@dataclass
class _Position:
    qty: float = 0.0
    cash: float = 0.0
    opened_notional: float = 0.0


class ShadowBook:
    def __init__(self, maker_fee_bps: float, latency_ms: int = 250) -> None:
        if not (math.isfinite(maker_fee_bps) and maker_fee_bps >= 0):
            raise ValueError("maker_fee_bps must be >= 0: rebates are not assumed")
        if latency_ms < 0:
            raise ValueError("latency_ms must be >= 0")
        self._fee = maker_fee_bps / 1e4
        self._latency = latency_ms
        self._next_id = 1
        self._quotes: dict[str, tuple[float, float]] = {}
        self._positions: dict[tuple[str, str], _Position] = defaultdict(_Position)
        self.orders: dict[int, ShadowOrder] = {}
        self.round_trips: list[RoundTrip] = []

    def on_quote(self, symbol: str, bid: float, ask: float) -> None:
        if not (0 < bid < ask < math.inf):
            self._quotes.pop(symbol, None)  # crossed or bad book: refuse new orders until it clears
            return
        self._quotes[symbol] = (bid, ask)

    def place(self, pod: str, symbol: str, side: str, limit_px: float, qty: float, ts_ms: int) -> int | None:
        """Post-only. Returns the order id, or None if there is no valid quote or it would cross."""
        if side not in ("buy", "sell") or not (0 < limit_px < math.inf and 0 < qty < math.inf):
            raise ValueError("bad order")
        if symbol not in self._quotes:
            return None
        bid, ask = self._quotes[symbol]
        if (side == "buy" and limit_px >= ask) or (side == "sell" and limit_px <= bid):
            return None
        order = ShadowOrder(self._next_id, pod, symbol, side, limit_px, qty, ts_ms + self._latency)
        self._next_id += 1
        self.orders[order.order_id] = order
        return order.order_id

    def cancel(self, order_id: int) -> bool:
        return self.orders.pop(order_id, None) is not None

    def on_trade(self, symbol: str, px: float, qty: float, ts_ms: int) -> list[ShadowFill]:
        """Apply one public trade. One print's size is shared by our orders, best price first."""
        if not (0 < px < math.inf and 0 < qty < math.inf):
            return []
        hit = [o for o in self.orders.values() if o.symbol == symbol and ts_ms > o.live_from_ms
               and (px < o.limit_px if o.side == "buy" else px > o.limit_px)]
        hit.sort(key=lambda o: (-abs(o.limit_px - px), o.order_id))
        fills = []
        for o in hit:
            take = min(o.remaining, qty)
            if take <= 0:
                break
            qty -= take
            o.remaining -= take
            if o.remaining <= _DUST * take:
                del self.orders[o.order_id]
            fill = ShadowFill(o.order_id, o.pod, symbol, o.side, o.limit_px, take,
                              take * o.limit_px * self._fee, ts_ms)
            fills.append(fill)
            self._account(fill)
        return fills

    def position(self, pod: str, symbol: str) -> float:
        p = self._positions.get((pod, symbol))
        return p.qty if p else 0.0

    def _account(self, f: ShadowFill) -> None:
        p = self._positions[(f.pod, f.symbol)]
        signed = f.qty if f.side == "buy" else -f.qty
        closing = min(abs(signed), abs(p.qty)) if p.qty * signed < 0 else 0.0
        if closing:
            self._apply(p, math.copysign(closing, signed), f.px, opening=False)
            if abs(p.qty) <= _DUST * closing:
                self.round_trips.append(RoundTrip(f.pod, f.symbol, f.ts_ms, p.cash / p.opened_notional))
                p.qty = p.cash = p.opened_notional = 0.0
        rest = abs(signed) - closing
        if rest > _DUST * abs(signed):
            self._apply(p, math.copysign(rest, signed), f.px, opening=True)

    def _apply(self, p: _Position, signed: float, px: float, opening: bool) -> None:
        notional = abs(signed) * px
        p.qty += signed
        p.cash -= signed * px + notional * self._fee
        if opening:
            p.opened_notional += notional


def rolling_expectancy(trips: Iterable[RoundTrip], now_ms: int) -> dict[str, tuple[float, int]]:
    """pod -> (mean net return per round trip, count) over the last 30 days."""
    by_pod: dict[str, list[float]] = defaultdict(list)
    for t in trips:
        if now_ms - WINDOW_MS < t.closed_ms <= now_ms:
            by_pod[t.pod].append(t.net_return)
    return {pod: (fmean(r), len(r)) for pod, r in by_pod.items()}


def allocate(trips: Iterable[RoundTrip], now_ms: int, breaker_state: State) -> dict[str, float]:
    """Pod weights, in proportion to positive 30-day expectancy.

    A pod with fewer than 30 round trips or no positive expectancy gets 0. No pod gets more than 40%;
    what the cap removes stays in cash. The breaker's multiplier scales everything.
    """
    stats = rolling_expectancy(trips, now_ms)
    score = {pod: mean if n >= MIN_ROUND_TRIPS and mean > 0 else 0.0 for pod, (mean, n) in stats.items()}
    total = sum(score.values())
    scale = SIZE_MULTIPLIER[breaker_state]
    return {pod: min(s / total, MAX_POD_WEIGHT) * scale if total > 0 else 0.0 for pod, s in sorted(score.items())}
