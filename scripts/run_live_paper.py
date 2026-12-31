#!/usr/bin/env python3
"""Live-data paper trading runner.

Connects to Hyperliquid MAINNET public WebSocket (read-only, no key required).
Market data reflects real BTC/SOL prices; orders are never sent anywhere (paper mode).
Runs TradingLoop in paper mode: PaperVenue, MockJev unless --jev=live is specified.
Fires candle-close every pcfg.candle_ms milliseconds aligned to wall-clock boundaries.
Handles SIGINT / SIGTERM cleanly: stops feed, drains queue, exits.

Usage:
    uv run --extra live python scripts/run_live_paper.py --equity 10000 --runtime runtime/live_paper

HL_TESTNET_PRIVATE_KEY is NOT required here (market data is public).
It is only needed for scripts/reconcile.py, which loads it from .env automatically.
"""
import argparse
import logging
import signal
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
logger = logging.getLogger("run_live_paper")


def _align_to_next_candle(candle_ms: int) -> float:
    now_ms = time.time() * 1000
    return now_ms - (now_ms % candle_ms) + candle_ms


def main() -> None:
    parser = argparse.ArgumentParser(description="Live testnet feed + paper venue runner")
    parser.add_argument("--equity", type=float, default=10_000.0)
    parser.add_argument("--runtime", default="runtime/live_paper")
    parser.add_argument("--jev", default="mock", choices=["mock", "live"])
    parser.add_argument("--ws-url", default=None, help="Override WebSocket URL (default: HL mainnet public)")
    parser.add_argument("--skip-gate", action="store_true",
                        help="bypass approval gate — development/testing only, never for real runs")
    args = parser.parse_args()

    runtime = Path(args.runtime)

    from hive_trader.app import build_loop
    from hive_trader.feeds.hyperliquid import MAINNET_WS, HyperliquidFeed
    from hive_trader.finalists import FINALISTS

    ws_url = args.ws_url or MAINNET_WS
    traded_symbols = [f.venue_symbol for f in FINALISTS]
    context_symbols = ["ETH"]

    if args.skip_gate:
        logger.warning(
            "*** WARNING: --skip-gate is active — approval gate is BYPASSED. "
            "For development and testing only. Never use this flag in a real paper run. ***"
        )

    logger.info("building loop: mode=paper equity=%.2f jev=%s", args.equity, args.jev)
    loop = build_loop("paper", runtime, args.equity, jev=args.jev, skip_gate=args.skip_gate)
    if loop.risk.restored:
        logger.info("resumed saved book: equity=%.2f drawdown=%.2f%%",
                    loop.risk.equity(), loop.risk.drawdown() * 100)

    feed = HyperliquidFeed(
        symbols=traded_symbols,
        context_symbols=context_symbols,
        ws_url=ws_url,
    )

    _shutdown = threading.Event()

    def _handle_signal(sig, frame):
        logger.info("signal %s received — stopping", sig)
        _shutdown.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    candle_ms = loop.pcfg.candle_ms
    _next_candle: list[float] = [_align_to_next_candle(candle_ms)]
    _timer: list[threading.Timer | None] = [None]

    def _fire_candle() -> None:
        if _shutdown.is_set():
            return
        as_of = int(_next_candle[0])
        now_ms = int(time.time() * 1000)
        logger.info("candle_close as_of=%d", as_of)
        try:
            from hive_trader.types import Verdict
            decisions = loop.on_candle_close(as_of, now_ms=now_ms)
            fires = [d for d in decisions if d.verdict == Verdict.FIRE]
            if fires:
                logger.info("%d FIRE(s): %s", len(fires),
                            [(d.symbol, d.direction) for d in fires])
        except Exception:
            logger.exception("on_candle_close raised")
        _next_candle[0] += candle_ms
        delay = max(0.0, (_next_candle[0] - time.time() * 1000) / 1000.0)
        t = threading.Timer(delay, _fire_candle)
        t.daemon = True
        _timer[0] = t
        if not _shutdown.is_set():
            t.start()

    logger.info("starting feed: ws=%s traded=%s context=%s", ws_url, traded_symbols, context_symbols)
    feed.start()

    delay = max(0.0, (_next_candle[0] - time.time() * 1000) / 1000.0)
    t = threading.Timer(delay, _fire_candle)
    t.daemon = True
    _timer[0] = t
    t.start()

    try:
        while not _shutdown.is_set():
            try:
                ev = feed.queue.get(timeout=0.1)
            except Exception:
                continue
            try:
                loop.on_event(ev)
            except Exception:
                logger.exception("on_event raised for %s", getattr(ev, "symbol", "?"))
    finally:
        logger.info("shutting down — draining queue")
        feed.stop()
        if _timer[0]:
            _timer[0].cancel()
        drained = 0
        while not feed.queue.empty():
            try:
                loop.on_event(feed.queue.get_nowait())
                drained += 1
            except Exception:
                break
        logger.info("drained %d residual events; equity=%.2f", drained, loop.risk.equity())


if __name__ == "__main__":
    main()
