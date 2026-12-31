import json
import queue
import time
from pathlib import Path

import pytest

FIXTURE = Path(__file__).parent / "fixtures" / "hl_feed_sample.json"


def _load_fixture():
    return json.loads(FIXTURE.read_text())["messages"]


# ── parse_message tests ──────────────────────────────────────────────────────

def test_parse_l2book_btc():
    from hive_trader.feeds.hyperliquid import parse_message
    from hive_trader.types import BookUpdate
    msgs = _load_fixture()
    recv_ts = 1_735_550_000_100
    results = parse_message(msgs[0], recv_ts)
    assert len(results) == 1
    ev = results[0]
    assert isinstance(ev, BookUpdate)
    assert ev.symbol == "BTC"
    assert ev.recv_ts == recv_ts
    assert ev.exchange_ts == 1_735_550_000_000
    assert len(ev.bids) == 5 and len(ev.asks) == 5
    assert ev.bids[0].price == 96000.0
    assert ev.asks[0].price == 96001.0


def test_parse_trades_btc():
    from hive_trader.feeds.hyperliquid import parse_message
    from hive_trader.types import TradePrint
    msgs = _load_fixture()
    recv_ts = 1_735_550_001_100
    results = parse_message(msgs[1], recv_ts)
    assert len(results) == 2
    assert isinstance(results[0], TradePrint)
    assert results[0].taker_side == "buy"   # side "B"
    assert results[0].recv_ts == recv_ts
    assert results[1].taker_side == "sell"  # side "A"


def test_parse_funding_btc():
    from hive_trader.feeds.hyperliquid import parse_message
    from hive_trader.types import FundingUpdate
    msgs = _load_fixture()
    recv_ts = 1_735_550_003_000
    results = parse_message(msgs[3], recv_ts)
    assert len(results) == 1
    fu = results[0]
    assert isinstance(fu, FundingUpdate)
    assert fu.symbol == "BTC"
    assert fu.recv_ts == recv_ts
    # HL "funding" field is 1-hour rate; rate_8h = rate_1h * 8
    assert abs(fu.rate_8h - 0.00080) < 1e-9


def test_parse_subscription_response_returns_empty():
    from hive_trader.feeds.hyperliquid import parse_message
    msgs = _load_fixture()
    assert parse_message(msgs[4], 0) == []


def test_parse_unknown_channel_returns_empty():
    from hive_trader.feeds.hyperliquid import parse_message
    msgs = _load_fixture()
    assert parse_message(msgs[5], 0) == []


def test_parse_recv_ts_is_independent_of_exchange_ts():
    """recv_ts must be the value we pass in, not the exchange timestamp."""
    from hive_trader.feeds.hyperliquid import parse_message
    msgs = _load_fixture()
    recv_ts = 9_999_999_999_999
    results = parse_message(msgs[0], recv_ts)
    assert results[0].recv_ts == recv_ts
    assert results[0].exchange_ts != recv_ts  # exchange_ts comes from the message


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
