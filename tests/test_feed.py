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
