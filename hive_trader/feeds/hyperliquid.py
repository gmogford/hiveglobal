"""Hyperliquid WebSocket message parser.

parse_message: converts raw HL WS JSON → our event types. Stateless; testable offline.
HyperliquidFeed class is in Task 5.

Funding note: HL's `activeAssetCtx.ctx.funding` is a per-1h rate.
We store rate_8h = rate_1h * 8. Verify this against current HL API docs before G6.
"""
from __future__ import annotations

import logging

from ..types import BookLevel, BookUpdate, FundingUpdate, TradePrint

logger = logging.getLogger(__name__)


def parse_message(msg: dict, recv_ts: int) -> list:
    """Convert one raw HL WebSocket message dict to a list of our event types.

    Returns [] for subscription confirmations, unknown channels, or parse errors.
    recv_ts must be stamped by the caller at the moment of message arrival.
    """
    channel = msg.get("channel", "")
    data = msg.get("data", {})

    try:
        if channel == "l2Book":
            return _parse_l2book(data, recv_ts)
        elif channel == "trades":
            return _parse_trades(data, recv_ts)
        elif channel == "activeAssetCtx":
            return _parse_funding(data, recv_ts)
        # subscriptionResponse, pong, and unknown channels are intentionally ignored
        return []
    except (KeyError, ValueError, TypeError) as exc:
        logger.warning("parse_message: skipping malformed %s message: %s", channel, exc)
        return []


def _parse_l2book(data: dict, recv_ts: int) -> list:
    coin = data["coin"]
    exc_ts = int(data.get("time", recv_ts))
    levels = data.get("levels", [[], []])
    raw_bids = levels[0] if len(levels) > 0 else []
    raw_asks = levels[1] if len(levels) > 1 else []
    # HL sends each level as {"px": str, "sz": str, "n": int}
    bids = tuple(BookLevel(float(lvl["px"]), float(lvl["sz"])) for lvl in raw_bids)
    asks = tuple(BookLevel(float(lvl["px"]), float(lvl["sz"])) for lvl in raw_asks)
    return [BookUpdate(symbol=coin, exchange_ts=exc_ts, recv_ts=recv_ts, bids=bids, asks=asks)]


def _parse_trades(data: list, recv_ts: int) -> list:
    events = []
    for t in (data if isinstance(data, list) else []):
        coin = t["coin"]
        taker_side = "buy" if t.get("side") == "B" else "sell"
        events.append(TradePrint(
            symbol=coin,
            exchange_ts=int(t.get("time", recv_ts)),
            recv_ts=recv_ts,
            price=float(t["px"]),
            size=float(t["sz"]),
            taker_side=taker_side,
        ))
    return events


def _parse_funding(data: dict, recv_ts: int) -> list:
    coin = data["coin"]
    ctx = data.get("ctx", {})
    funding_str = ctx.get("funding")
    if funding_str is None:
        return []
    rate_1h = float(funding_str)
    rate_8h = rate_1h * 8  # HL "funding" is per-1h rate; verify against current HL API docs
    return [FundingUpdate(symbol=coin, exchange_ts=recv_ts, recv_ts=recv_ts, rate_8h=rate_8h)]


# ── HyperliquidFeed ──────────────────────────────────────────────────────────

try:
    import websockets
    import websockets.exceptions
    _WEBSOCKETS_AVAILABLE = True
except ImportError:
    _WEBSOCKETS_AVAILABLE = False

import asyncio
import json as _json_module
import queue as _queue_module
import threading
import time as _time

from .base import QUEUE_MAX

MAINNET_WS = "wss://api.hyperliquid.xyz/ws"   # public read-only; no key required
TESTNET_WS = "wss://api.hyperliquid-testnet.xyz/ws"  # override for testnet data

_RECONNECT_BASE_S = 1.0
_RECONNECT_MAX_S = 60.0
_STABLE_S = 30.0
_RECV_TIMEOUT_S = 1.0


class HyperliquidFeed:
    """Live market data from Hyperliquid via WebSocket.

    Runs an asyncio event loop in a background daemon thread. The main thread
    reads events from self.queue synchronously. Only puts events on the queue;
    never touches risk, policy, execution, or the trading loop.
    """

    def __init__(
        self,
        symbols: list,
        context_symbols: list | None = None,
        ws_url: str = MAINNET_WS,
        queue_max: int = QUEUE_MAX,
    ) -> None:
        if not _WEBSOCKETS_AVAILABLE:
            raise ImportError(
                "websockets is required: pip install 'hive-trader[live]'"
            )
        self._symbols = list(symbols)
        self._context = list(context_symbols or [])
        self._ws_url = ws_url
        self._queue: _queue_module.Queue = _queue_module.Queue(maxsize=queue_max)
        self._stale: set = set()
        self._stale_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def queue(self) -> _queue_module.Queue:
        return self._queue

    def is_stale(self, symbol: str) -> bool:
        with self._stale_lock:
            return symbol in self._stale

    def _put_event(self, ev) -> None:
        """Put ev on the queue. On overflow: log warning and mark symbol stale."""
        sym = getattr(ev, "symbol", None)
        try:
            self._queue.put_nowait(ev)
            if sym:
                with self._stale_lock:
                    self._stale.discard(sym)
        except _queue_module.Full:
            if sym:
                with self._stale_lock:
                    self._stale.add(sym)
                logger.warning("feed queue full for %s; marking stale", sym)

    def start(self) -> None:
        """Start the background feed thread. Idempotent."""
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, daemon=True, name="hl-feed"
        )
        self._thread.start()

    def stop(self) -> None:
        """Signal shutdown and block until the thread exits (up to 10 s)."""
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=10)

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(self._connect_loop())
        finally:
            loop.close()

    async def _connect_loop(self) -> None:
        backoff = _RECONNECT_BASE_S
        while not self._stop_event.is_set():
            try:
                async with websockets.connect(
                    self._ws_url, close_timeout=2, ping_interval=20
                ) as ws:
                    await self._subscribe(ws)
                    connected_at = _time.monotonic()
                    while not self._stop_event.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=_RECV_TIMEOUT_S)
                        except asyncio.TimeoutError:
                            continue
                        recv_ts = int(_time.time() * 1000)
                        try:
                            msg = _json_module.loads(raw)
                        except _json_module.JSONDecodeError:
                            logger.warning("feed: invalid JSON skipped")
                            continue
                        for ev in parse_message(msg, recv_ts):
                            self._put_event(ev)
                        if _time.monotonic() - connected_at >= _STABLE_S:
                            backoff = _RECONNECT_BASE_S
                            connected_at = _time.monotonic()
                    return
            except Exception as exc:
                if self._stop_event.is_set():
                    return
                logger.warning("feed: disconnected (%s); retry in %.1fs", exc, backoff)
                deadline = _time.monotonic() + backoff
                while _time.monotonic() < deadline and not self._stop_event.is_set():
                    await asyncio.sleep(min(0.5, deadline - _time.monotonic()))
                backoff = min(backoff * 2, _RECONNECT_MAX_S)

    async def _subscribe(self, ws) -> None:
        all_syms = self._symbols + self._context
        for sym in all_syms:
            await ws.send(_json_module.dumps(
                {"method": "subscribe", "subscription": {"type": "l2Book", "coin": sym}}
            ))
        for sym in self._symbols:
            await ws.send(_json_module.dumps(
                {"method": "subscribe", "subscription": {"type": "trades", "coin": sym}}
            ))
            await ws.send(_json_module.dumps(
                {"method": "subscribe", "subscription": {"type": "activeAssetCtx", "coin": sym}}
            ))
