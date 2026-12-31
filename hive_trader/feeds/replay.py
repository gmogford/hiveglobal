"""ReplayFeed: deterministic event replay for offline tests.

Takes pre-constructed typed events (BookUpdate / TradePrint / FundingUpdate) and puts
them on a queue immediately on start(). The feed thread is never involved; this is
intentionally synchronous for reproducible tests.
"""
from __future__ import annotations

import queue

from .base import QUEUE_MAX


class ReplayFeed:
    """Synchronous replay of pre-constructed events. For tests only."""
    name = "replay"

    def __init__(self, events: list, queue_max: int = QUEUE_MAX) -> None:
        self._events = list(events)
        self._queue: queue.Queue = queue.Queue(maxsize=queue_max)
        self._stale: set[str] = set()

    @property
    def queue(self) -> queue.Queue:
        return self._queue

    def start(self) -> None:
        for ev in self._events:
            sym = getattr(ev, "symbol", None)
            try:
                self._queue.put_nowait(ev)
                if sym:
                    self._stale.discard(sym)
            except queue.Full:
                if sym:
                    self._stale.add(sym)

    def stop(self) -> None:
        pass  # no thread to stop

    def is_stale(self, symbol: str) -> bool:
        return symbol in self._stale
