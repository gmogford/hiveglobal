"""DataFeed Protocol and shared constants."""
from __future__ import annotations

import queue
from typing import Protocol

QUEUE_MAX = 2_000  # bounded queue; overflow → stale-not-drop


class DataFeed(Protocol):
    @property
    def queue(self) -> queue.Queue: ...

    def start(self) -> None:
        """Start the feed. Idempotent if already running."""
        ...

    def stop(self) -> None:
        """Signal shutdown and block until the feed thread exits."""
        ...

    def is_stale(self, symbol: str) -> bool:
        """True if the last put for this symbol overflowed the queue."""
        ...
