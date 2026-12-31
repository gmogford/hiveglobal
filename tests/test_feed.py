"""Feed parser and HyperliquidFeed tests.

Fixture: tests/fixtures/hl_real_messages.json — real mainnet WS messages.
Regenerate with: uv run --extra dev python scripts/record_ws_fixtures.py
"""
import json
import queue
import time
from pathlib import Path

import pytest

FIXTURE = Path(__file__).parent / "fixtures" / "hl_real_messages.json"


def _load() -> list[dict]:
    return json.loads(FIXTURE.read_text())["messages"]


def _first(msgs: list[dict], channel: str, coin: str | None = None) -> dict | None:
    """Return the first message matching channel (and optionally coin)."""
    for m in msgs:
        if m.get("channel") != channel:
            continue
        if coin is None:
            return m
        data = m.get("data", {})
        if isinstance(data, dict) and data.get("coin") == coin:
            return m
        if isinstance(data, list) and data and isinstance(data[0], dict) and data[0].get("coin") == coin:
            return m
    return None


# ── parse_message tests ──────────────────────────────────────────────────────

def test_parse_l2book_btc():
    from hive_trader.feeds.hyperliquid import parse_message
    from hive_trader.types import BookUpdate

    msg = _first(_load(), "l2Book", "BTC")
    assert msg is not None, "fixture must contain a BTC l2Book message"
    recv_ts = int(time.time() * 1000)

    results = parse_message(msg, recv_ts)
    assert len(results) == 1
    ev = results[0]
    assert isinstance(ev, BookUpdate)
    assert ev.symbol == "BTC"
    assert ev.recv_ts == recv_ts
    assert ev.exchange_ts > 0
    assert len(ev.bids) > 0 and len(ev.asks) > 0
    assert ev.bids[0].price > 0 and ev.asks[0].price > 0
    assert ev.asks[0].price > ev.bids[0].price   # spread must be non-inverted


def test_parse_trades_btc():
    from hive_trader.feeds.hyperliquid import parse_message
    from hive_trader.types import TradePrint

    msg = _first(_load(), "trades", "BTC")
    assert msg is not None, "fixture must contain a BTC trades message"
    recv_ts = int(time.time() * 1000)

    results = parse_message(msg, recv_ts)
    assert len(results) >= 1
    for t in results:
        assert isinstance(t, TradePrint)
        assert t.symbol == "BTC"
        assert t.recv_ts == recv_ts
        assert t.price > 0
        assert t.size > 0
        assert t.taker_side in ("buy", "sell")


def test_parse_funding_btc():
    from hive_trader.feeds.hyperliquid import parse_message
    from hive_trader.types import FundingUpdate

    msg = _first(_load(), "activeAssetCtx", "BTC")
    assert msg is not None, "fixture must contain a BTC activeAssetCtx message"
    recv_ts = int(time.time() * 1000)

    results = parse_message(msg, recv_ts)
    assert len(results) == 1
    fu = results[0]
    assert isinstance(fu, FundingUpdate)
    assert fu.symbol == "BTC"
    assert fu.recv_ts == recv_ts
    # rate_8h = funding_1h * 8; check it's a finite float (sign may be positive or negative)
    assert isinstance(fu.rate_8h, float)


def test_parse_subscription_response_returns_empty():
    from hive_trader.feeds.hyperliquid import parse_message
    msg = {"channel": "subscriptionResponse", "data": {"method": "subscribe"}}
    assert parse_message(msg, 0) == []


def test_parse_unknown_channel_returns_empty():
    from hive_trader.feeds.hyperliquid import parse_message
    assert parse_message({"channel": "unknownChannel", "data": {}}, 0) == []


def test_parse_recv_ts_is_independent_of_exchange_ts():
    """recv_ts must be the value passed in, not the exchange timestamp from the message."""
    from hive_trader.feeds.hyperliquid import parse_message

    msg = _first(_load(), "l2Book", "BTC")
    recv_ts = 9_999_999_999_999   # far future — cannot match any real HL timestamp
    results = parse_message(msg, recv_ts)
    assert results[0].recv_ts == recv_ts
    assert results[0].exchange_ts != recv_ts


def test_no_parse_message_drops_real_fixture():
    """Every real l2Book, trades, and activeAssetCtx message in the fixture must yield
    at least one event. parse_message returns [] on malformed input; this test catches
    parser/format drift against the actual HL wire format."""
    from hive_trader.feeds.hyperliquid import parse_message

    recv_ts = int(time.time() * 1000)
    checked = 0
    failures = []
    for m in _load():
        ch = m.get("channel", "")
        if ch not in ("l2Book", "trades", "activeAssetCtx"):
            continue
        checked += 1
        events = parse_message(m, recv_ts)
        if not events:
            data = m.get("data", {})
            coin = data.get("coin", "?") if isinstance(data, dict) else "?"
            failures.append(f"{ch}/{coin}")

    assert checked > 0, "fixture contains no parseable messages"
    assert not failures, (
        f"{len(failures)}/{checked} real messages silently dropped by parse_message: {failures}"
    )


# ── ReplayFeed tests ─────────────────────────────────────────────────────────

def test_replay_feed_puts_events_on_queue():
    from hive_trader.feeds.replay import ReplayFeed
    from hive_trader.types import BookLevel, BookUpdate, TradePrint
    events = [
        BookUpdate("BTC", 1000, 1001, (BookLevel(100.0, 1.0),), (BookLevel(100.1, 1.0),)),
        TradePrint("BTC", 1001, 1002, 100.05, 0.5, "buy"),
    ]
    feed = ReplayFeed(events)
    feed.start()
    assert feed.queue.qsize() == 2
    ev0 = feed.queue.get_nowait()
    assert isinstance(ev0, BookUpdate)
    assert ev0.symbol == "BTC"


def test_replay_feed_stop_is_noop():
    from hive_trader.feeds.replay import ReplayFeed
    feed = ReplayFeed([])
    feed.start()
    feed.stop()   # must not raise


def test_replay_feed_is_stale_false_by_default():
    from hive_trader.feeds.replay import ReplayFeed
    feed = ReplayFeed([])
    feed.start()
    assert feed.is_stale("BTC") is False


# ── Dead-feed and stale-symbol integration tests ─────────────────────────────

def test_dead_feed_blocks_entries(tmp_path):
    """A silent feed must produce no FIRE verdicts after the staleness threshold."""
    from hive_trader.app import build_loop
    from hive_trader.jev.client import MockJev
    from hive_trader.sim import synthetic_events
    from hive_trader.types import Verdict

    loop = build_loop("paper", tmp_path, 10_000, skip_gate=True)
    loop.jev = MockJev(overrides={"BTC": {"p_long": 0.95, "direction": "long", "quality": "q3"}})

    # Build a live snapshot: 10 minutes of events at 60 updates/min.
    # Last BookUpdate recv_ts = start_ts + 599_040 ms (k=599, latency=40ms).
    # first_close = start_ts + 600_000 ms -> age_ms = 960 ms < max_snapshot_age_ms (2000 ms).
    start_ts = 1_790_000_000_000
    events = list(synthetic_events("BTC", start_ts, minutes=10, mid0=96_000.0, seed=42, vol_1m_bps=15))

    for ev in events:
        loop.on_event(ev)

    # First candle close — 600 s after start_ts; last event was 599.040 s in,
    # so age_ms ≈ 960 ms (well under the 2000 ms threshold).  Expect at least one FIRE.
    first_close = start_ts + 600_000
    decisions_live = loop.on_candle_close(first_close)
    assert any(d.verdict == Verdict.FIRE for d in decisions_live), (
        f"Expected at least one FIRE when feed is live; got: {decisions_live}"
    )

    # Advance time far beyond max_snapshot_age_ms (~2.8 hours = 10_000_000 ms).
    # No new events — feed is dead.  age_ms will be huge; policy must REJECT.
    stale_close = first_close + 10_000_000
    decisions_stale = loop.on_candle_close(stale_close)
    fire_count = sum(1 for d in decisions_stale if d.verdict == Verdict.FIRE)
    assert fire_count == 0, (
        f"Dead feed must produce zero FIRE verdicts, got {fire_count}: {decisions_stale}"
    )


def test_queue_overflow_marks_symbol_stale():
    """When a bounded queue overflows, the symbol must be marked stale."""
    from hive_trader.feeds.replay import ReplayFeed
    from hive_trader.types import BookLevel, BookUpdate

    events = [
        BookUpdate("BTC", 1000 + i, 1001 + i,
                   (BookLevel(100.0, 1.0),), (BookLevel(100.1, 1.0),))
        for i in range(5)
    ]
    feed = ReplayFeed(events, queue_max=2)
    feed.start()

    assert feed.is_stale("BTC"), "BTC must be stale after queue overflow"
    assert feed.queue.qsize() == 2


def test_hyperliquid_feed_put_event_overflow_marks_stale():
    """HyperliquidFeed._put_event marks the symbol stale on queue.Full."""
    from hive_trader.feeds.hyperliquid import HyperliquidFeed
    from hive_trader.types import BookLevel, BookUpdate

    feed = HyperliquidFeed(symbols=["BTC"], context_symbols=[], ws_url="wss://unused", queue_max=1)
    book = BookUpdate("BTC", 1000, 1001,
                      (BookLevel(100.0, 1.0),), (BookLevel(100.1, 1.0),))

    feed._put_event(book)   # fits
    assert feed.is_stale("BTC") is False

    feed._put_event(book)   # overflow
    assert feed.is_stale("BTC") is True
    assert feed.queue.qsize() == 1


def test_hyperliquid_feed_stale_clears_after_drain():
    from hive_trader.feeds.hyperliquid import HyperliquidFeed
    from hive_trader.types import BookLevel, BookUpdate

    feed = HyperliquidFeed(symbols=["BTC"], context_symbols=[], ws_url="wss://unused", queue_max=1)
    book = BookUpdate("BTC", 1000, 1001,
                      (BookLevel(100.0, 1.0),), (BookLevel(100.1, 1.0),))

    feed._put_event(book)   # fills queue
    feed._put_event(book)   # overflows, marks stale

    feed.queue.get_nowait()  # drain
    feed._put_event(book)   # fits again → clears stale
    assert feed.is_stale("BTC") is False
