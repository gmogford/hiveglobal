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
    bids = tuple(BookLevel(float(p), float(s)) for p, s in raw_bids)
    asks = tuple(BookLevel(float(p), float(s)) for p, s in raw_asks)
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
