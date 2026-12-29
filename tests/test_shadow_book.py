import math

import pytest

from kernel.circuit_breaker import State
from shadow.shadow_book import MIN_ROUND_TRIPS, WINDOW_MS, RoundTrip, ShadowBook, allocate, rolling_expectancy


@pytest.fixture
def book():
    b = ShadowBook(maker_fee_bps=1.5, latency_ms=100)
    b.on_quote("BTC", 99.0, 101.0)
    return b


@pytest.mark.parametrize("side,limit,touch,through", [("buy", 99, 99, 98.9), ("sell", 101, 101, 101.1)])
def test_only_trade_through_fills(book, side, limit, touch, through):
    book.place("a", "BTC", side, limit, 1, 0)
    assert book.on_trade("BTC", touch, 1000, 200) == []
    (f,) = book.on_trade("BTC", through, 1000, 201)
    assert (f.px, f.qty) == (limit, 1)            # our price, no improvement
    assert f.fee == pytest.approx(limit * 1.5e-4)
    assert not book.orders


def test_trades_before_order_is_live_do_not_fill(book):
    book.place("a", "BTC", "buy", 99, 1, 1000)
    assert book.on_trade("BTC", 98, 5, 1100) == []
    assert len(book.on_trade("BTC", 98, 5, 1101)) == 1


def test_print_size_is_shared_best_price_first(book):
    lo, hi = book.place("a", "BTC", "buy", 98, 1, 0), book.place("b", "BTC", "buy", 99, 1, 0)
    assert [(f.order_id, f.qty) for f in book.on_trade("BTC", 97, 1.5, 200)] == [(hi, 1), (lo, 0.5)]
    assert book.orders[lo].remaining == 0.5


def test_post_only_and_bad_quotes(book):
    assert book.place("a", "BTC", "buy", 101, 1, 0) is None
    assert book.place("a", "BTC", "sell", 99, 1, 0) is None
    assert book.place("a", "ETH", "buy", 1, 1, 0) is None
    book.on_quote("BTC", 102, 101)
    assert book.place("a", "BTC", "buy", 90, 1, 0) is None
    with pytest.raises(ValueError):
        book.place("a", "BTC", "buy", math.nan, 1, 0)


def test_cancel_and_other_symbol(book):
    oid = book.place("a", "BTC", "buy", 99, 1, 0)
    assert book.on_trade("ETH", 1, 5, 200) == []
    assert book.cancel(oid) and not book.cancel(oid)
    assert book.on_trade("BTC", 90, 5, 200) == []


def test_round_trip_return_is_net_of_both_fees_despite_partials(book):
    book.place("a", "BTC", "buy", 99, 2, 0)
    book.on_trade("BTC", 98, 0.5, 200)
    book.on_trade("BTC", 98, 9, 201)
    book.place("a", "BTC", "sell", 101, 2, 300)
    book.on_trade("BTC", 102, 1.3, 500)
    assert not book.round_trips
    book.on_trade("BTC", 102, 9, 501)
    (t,) = book.round_trips
    assert t.net_return == pytest.approx((2 - 200 * 1.5e-4) / 99) and book.position("a", "BTC") == 0


def test_flip_closes_one_trip_and_opens_another(book):
    book.place("a", "BTC", "sell", 101, 1, 0)
    book.on_trade("BTC", 102, 9, 200)
    book.place("a", "BTC", "buy", 99, 3, 300)
    book.on_trade("BTC", 98, 9, 500)
    assert len(book.round_trips) == 1 and book.position("a", "BTC") == pytest.approx(2)
    assert book.round_trips[0].net_return == pytest.approx((2 - 200 * 1.5e-4) / 101)


@pytest.mark.parametrize("last,ref", [(100, 99), (97, 97)])
def test_forced_exit_pays_spread_slippage_and_taker_fee(book, last, ref):
    book.place("a", "BTC", "buy", 99, 2, 0)
    book.on_trade("BTC", 98, 9, 200)
    book.on_trade("BTC", last, 1, 201)
    f = book.close_at_market("a", "BTC", 300)
    px = ref * (1 - 3e-4)
    assert (f.side, f.qty, f.maker, f.px, f.fee) == ("sell", 2, False, pytest.approx(px), pytest.approx(2 * px * 4.5e-4))
    assert book.net_value() == pytest.approx(2 * (px - 99) - 198 * 1.5e-4 - f.fee)
    assert book.close_at_market("a", "BTC", 301) is None


NOW = 100 * 86_400_000


def trips(pod, ret, n=MIN_ROUND_TRIPS, at=NOW):
    return [RoundTrip(pod, "BTC", at, ret)] * n


def test_window_edges():
    t = trips("a", 0.01, 1, NOW - WINDOW_MS) + trips("a", 0.02, 1, NOW - WINDOW_MS + 1) + trips("a", 9, 1, NOW + 1)
    assert rolling_expectancy(t, NOW) == {"a": (0.02, 1)}


def test_allocation():
    t = trips("a", 0.003) + trips("b", 0.001) + trips("c", 0.001) + trips("loser", -0.01) + trips("new", 1.0, 29)
    w = allocate(t, NOW, State.GREEN)
    assert w == pytest.approx({"a": 0.4, "b": 0.2, "c": 0.2, "loser": 0, "new": 0})  # a's 60% is capped
    assert allocate(t, NOW, State.YELLOW)["b"] == pytest.approx(0.1)
    assert set(allocate(t, NOW, State.ORANGE).values()) == {0}
    assert set(allocate(t, NOW, State.RED).values()) == {0}
    assert allocate([], NOW, State.GREEN) == {}
