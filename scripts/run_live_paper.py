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
import json
import logging
import os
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

_HB_INTERVAL_S = 60.0  # patchable in tests


def _heartbeat(
    traded: list,
    all_syms: list,
    counts: dict,
    last_mid: dict,
    last_book_ts: dict,
    now_ms: int,
    interval_s: float = _HB_INTERVAL_S,
    status_path: Path | None = None,
) -> None:
    """Emit one heartbeat INFO line; WARNING for each traded symbol with zero book updates.

    With status_path, also write status.json for the dashboard.
    """
    for sym in traded:
        if counts.get(sym, 0) == 0:
            logger.warning("heartbeat: %s — 0 book updates in the last %.0fs", sym, interval_s)
    parts = []
    traded_set = set(traded)
    for sym in all_syms:
        count = counts.get(sym, 0)
        mid = last_mid.get(sym)
        age_ms = now_ms - last_book_ts[sym] if sym in last_book_ts else None
        mid_str = f"{mid:.2f}" if mid is not None else "n/a"
        age_str = f"{age_ms}ms" if age_ms is not None else "n/a"
        if sym in traded_set:
            parts.append(f"{sym} mid={mid_str} age={age_str} books_60s={count}")
        else:
            parts.append(f"{sym} books_60s={count}")
    logger.info("heartbeat: %s", "  |  ".join(parts))
    if status_path is not None:
        payload = {"ts_ms": now_ms, "mode": "paper", "symbols": {
            sym: {"mid": last_mid.get(sym), "last_book_ts_ms": last_book_ts.get(sym),
                  "books_60s": counts.get(sym, 0)} for sym in all_syms}}
        try:
            tmp = status_path.parent / ".status.tmp"
            tmp.write_text(json.dumps(payload))
            os.replace(tmp, status_path)
        except OSError:  # monitoring must never stop the trading loop
            logger.warning("status write failed", exc_info=True)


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

    from hive_trader.types import BookUpdate as _BookUpdate
    _hb_counts: dict[str, int] = {}
    _hb_mid: dict[str, float] = {}
    _hb_book_ts: dict[str, int] = {}
    _next_hb: float = time.time() + _HB_INTERVAL_S
    _all_syms = traded_symbols + context_symbols

    try:
        while not _shutdown.is_set():
            try:
                ev = feed.queue.get(timeout=0.1)
            except Exception:
                ev = None

            if ev is not None:
                if isinstance(ev, _BookUpdate) and ev.bids and ev.asks:
                    sym = ev.symbol
                    _hb_counts[sym] = _hb_counts.get(sym, 0) + 1
                    _hb_mid[sym] = (ev.bids[0].price + ev.asks[0].price) / 2
                    _hb_book_ts[sym] = ev.recv_ts
                try:
                    loop.on_event(ev)
                except Exception:
                    logger.exception("on_event raised for %s", getattr(ev, "symbol", "?"))

            now = time.time()
            if now >= _next_hb:
                _heartbeat(traded_symbols, _all_syms, _hb_counts, _hb_mid, _hb_book_ts,
                           int(now * 1000), status_path=runtime / "status.json")
                for sym in list(_hb_counts):
                    _hb_counts[sym] = 0
                _next_hb = now + _HB_INTERVAL_S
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
