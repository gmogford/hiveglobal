"""Tests for HyperliquidTestnetVenue. All HTTP calls are mocked — no real network."""
import pytest
from unittest.mock import patch, MagicMock


# Well-known Hardhat/Foundry test key — public, never holds real funds
_TEST_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"


def _make_venue():
    from hive_trader.execution.hyperliquid import HyperliquidTestnetVenue
    with patch.object(HyperliquidTestnetVenue, '_fetch_asset_meta'):
        venue = HyperliquidTestnetVenue(_TEST_KEY)
    venue._asset_ids = {"BTC": 0, "SOL": 1}
    return venue


def test_empty_private_key_raises():
    from hive_trader.execution.hyperliquid import HyperliquidTestnetVenue
    with pytest.raises(ValueError, match="private_key"):
        HyperliquidTestnetVenue("")


def test_none_private_key_raises():
    from hive_trader.execution.hyperliquid import HyperliquidTestnetVenue
    with pytest.raises((ValueError, TypeError)):
        HyperliquidTestnetVenue(None)


def test_testnet_base_url_contains_testnet():
    from hive_trader.execution.hyperliquid import HyperliquidTestnetVenue
    assert "testnet" in HyperliquidTestnetVenue.TESTNET_BASE
    assert "mainnet" not in HyperliquidTestnetVenue.TESTNET_BASE


def test_testnet_base_cannot_be_set_on_instance():
    """Instance-level assignment of TESTNET_BASE must raise PermissionError."""
    venue = _make_venue()
    with pytest.raises(PermissionError):
        venue.TESTNET_BASE = "https://evil.example.com"


def test_venue_name_is_hl_testnet():
    assert _make_venue().name == "hl_testnet"


def test_submit_returns_fills_on_success():
    from hive_trader.types import BookLevel, BookUpdate, Order
    venue = _make_venue()
    order = Order(
        client_id="test-1", symbol="BTC", side="buy", qty=0.001,
        limit_px=96100.0, reduce_only=False,
        created_ts=1_735_550_000_000, reason="test",
    )
    book = BookUpdate(
        symbol="BTC", exchange_ts=1_735_550_000_000, recv_ts=1_735_550_000_050,
        bids=(BookLevel(96000.0, 1.0),), asks=(BookLevel(96001.0, 1.0),),
    )
    mock_response = {
        "status": "ok",
        "response": {"type": "order", "data": {
            "statuses": [{"filled": {"totalSz": "0.001", "avgPx": "96001.0", "oid": 999}}]
        }}
    }
    with patch.object(venue, "_post", return_value=mock_response):
        fills = venue.submit(order, book)
    assert len(fills) == 1
    f = fills[0]
    assert f.client_id == "test-1"
    assert f.symbol == "BTC"
    assert f.side == "buy"
    assert abs(f.qty - 0.001) < 1e-9
    assert abs(f.px - 96001.0) < 1e-6


def test_submit_returns_empty_on_no_fill():
    from hive_trader.types import BookLevel, BookUpdate, Order
    venue = _make_venue()
    order = Order("test-2", "BTC", "buy", 0.001, 95000.0, False, 1_735_550_000_000, "test")
    book = BookUpdate("BTC", 0, 0, (BookLevel(96000.0, 1.0),), (BookLevel(96001.0, 1.0),))
    mock_response = {
        "status": "ok",
        "response": {"type": "order", "data": {"statuses": [{"resting": {"oid": 1}}]}}
    }
    with patch.object(venue, "_post", return_value=mock_response):
        fills = venue.submit(order, book)
    assert fills == []


def test_fetch_positions_parses_response():
    venue = _make_venue()
    mock_response = {
        "assetPositions": [
            {"position": {"coin": "BTC", "szi": "0.05000", "entryPx": "96000.0"}},
            {"position": {"coin": "SOL", "szi": "-2.00000", "entryPx": "210.0"}},
        ]
    }
    with patch.object(venue, "_post_info", return_value=mock_response):
        positions = venue.fetch_positions()
    assert abs(positions["BTC"] - 0.05) < 1e-9
    assert abs(positions["SOL"] - (-2.0)) < 1e-9


# ── Known-answer signing test ─────────────────────────────────────────────────

def test_sign_action_matches_hyperliquid_sdk():
    """Known-answer: _sign_action must produce a byte-for-byte identical signature to the
    official hyperliquid-python-sdk. Covers: msgpack encoding, keccak256 connection_id,
    b'\\x00' vault flag, and {r,s,v} format. Any drift breaks testnet order submission."""
    from eth_account import Account
    from hyperliquid.utils.signing import sign_l1_action
    from hive_trader.execution.hyperliquid import HyperliquidTestnetVenue

    # Fixed test key — Hardhat/Foundry default, public, never holds real funds
    TEST_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
    NONCE = 1_735_550_000_000

    action = {
        "type": "order",
        "orders": [{"a": 0, "b": True, "p": "96100.0", "s": "0.001",
                    "r": False, "t": {"limit": {"tif": "Ioc"}}}],
        "grouping": "na",
    }

    # SDK reference signature: vault_address=None, expires_after=None, testnet (is_mainnet=False)
    wallet = Account.from_key(TEST_KEY)
    sdk_sig = sign_l1_action(wallet, action, None, NONCE, None, is_mainnet=False)

    # Our implementation
    with patch.object(HyperliquidTestnetVenue, "_fetch_asset_meta"):
        venue = HyperliquidTestnetVenue(TEST_KEY)
    our_sig = venue._sign_action(action, NONCE)

    assert our_sig["r"] == sdk_sig["r"], f"r mismatch: {our_sig['r']} != {sdk_sig['r']}"
    assert our_sig["s"] == sdk_sig["s"], f"s mismatch: {our_sig['s']} != {sdk_sig['s']}"
    assert our_sig["v"] == sdk_sig["v"], f"v mismatch: {our_sig['v']} != {sdk_sig['v']}"


def test_sign_action_uses_testnet_source_not_mainnet():
    """source='b' (testnet) must be present and 'a' (mainnet) must not appear in _sign_action.
    Covered by the known-answer test via signature comparison; this makes the invariant explicit."""
    import inspect
    from hive_trader.execution.hyperliquid import HyperliquidTestnetVenue
    src = inspect.getsource(HyperliquidTestnetVenue._sign_action)
    assert '"source": "b"' in src, "testnet source 'b' missing from _sign_action"
    assert '"source": "a"' not in src, "mainnet source 'a' found in _sign_action"
