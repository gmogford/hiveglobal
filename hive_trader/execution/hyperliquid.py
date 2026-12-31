"""Hyperliquid testnet venue adapter. Testnet ONLY — no mainnet URLs exist in this file.

Authentication: EIP-712 signed orders via eth-account.
Key must be loaded from HL_TESTNET_PRIVATE_KEY env var or .env file.
The key must belong to a fresh wallet that never holds real funds.
Never log, print or include the key in tracebacks.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.request
import urllib.error

import msgpack
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak, to_hex

from ..types import BookUpdate, Fill, Order

logger = logging.getLogger(__name__)


class HyperliquidTestnetError(RuntimeError):
    pass


class HyperliquidTestnetVenue:
    TESTNET_BASE: str = "https://api.hyperliquid-testnet.xyz"
    name = "hl_testnet"

    # HL testnet uses chainId 1337 for action signing
    _CHAIN_ID = 1337

    def __init__(self, private_key: str) -> None:
        if not private_key:
            raise ValueError("private_key is required and must not be empty")
        self._account = Account.from_key(private_key)
        self._address: str = self._account.address
        self._asset_ids: dict[str, int] = {}
        self._fetch_asset_meta()

    def __setattr__(self, name: str, value: object) -> None:
        if name == "TESTNET_BASE":
            raise PermissionError("TESTNET_BASE is immutable; this adapter is testnet-only")
        super().__setattr__(name, value)

    # ── Venue Protocol ────────────────────────────────────────────────────────

    def submit(self, order: Order, book: BookUpdate) -> list[Fill]:
        """Submit a marketable-limit IOC order to Hyperliquid testnet. Returns fills."""
        asset_id = self._asset_ids.get(order.symbol)
        if asset_id is None:
            raise HyperliquidTestnetError(f"unknown asset: {order.symbol}")

        nonce = int(time.time() * 1000)
        action = {
            "type": "order",
            "orders": [{
                "a": asset_id,
                "b": order.side == "buy",
                "p": str(order.limit_px),
                "s": str(order.qty),
                "r": order.reduce_only,
                "t": {"limit": {"tif": "Ioc"}},
            }],
            "grouping": "na",
        }
        sig = self._sign_action(action, nonce)
        payload = {"action": action, "nonce": nonce, "signature": sig}
        response = self._post("/exchange", payload)
        return self._parse_fills(response, order, nonce)

    def fetch_positions(self) -> dict[str, float]:
        """Fetch current open positions from testnet. Returns {symbol: signed_qty}."""
        response = self._post_info({"type": "clearinghouseState", "user": self._address})
        result: dict[str, float] = {}
        for entry in response.get("assetPositions", []):
            pos = entry.get("position", {})
            coin = pos.get("coin", "")
            szi = pos.get("szi", "0")
            if coin:
                result[coin] = float(szi)
        return result

    # ── internals ─────────────────────────────────────────────────────────────

    def _fetch_asset_meta(self) -> None:
        """Fetch coin->asset_id mapping from HL testnet /info. Logs and continues on failure."""
        try:
            data = self._post_info({"type": "meta"})
            self._asset_ids = {
                u["name"]: i for i, u in enumerate(data.get("universe", []))
            }
        except Exception as exc:
            logger.warning("failed to fetch asset metadata: %s: %s", type(exc).__name__, exc)

    def _sign_action(self, action: dict, nonce: int) -> dict:
        """Sign an action using EIP-712 (HL testnet signing domain).

        Uses the Agent type per HL's signing spec. source="b" means testnet.
        Encoding matches the official SDK: msgpack(action) + nonce_8bytes + 0x00 (no vault).
        Verify chainId and domain fields against current HL testnet API docs before G6.
        """
        # SDK encoding: msgpack(action) + nonce (8 big-endian bytes) + 0x00 (vault_address=None)
        data = msgpack.packb(action)
        data += nonce.to_bytes(8, "big")
        data += b"\x00"
        connection_id = keccak(data)

        typed_data = {
            "domain": {
                "chainId": self._CHAIN_ID,
                "name": "Exchange",
                "verifyingContract": "0x0000000000000000000000000000000000000000",
                "version": "1",
            },
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                    {"name": "verifyingContract", "type": "address"},
                ],
                "Agent": [
                    {"name": "source", "type": "string"},
                    {"name": "connectionId", "type": "bytes32"},
                ],
            },
            "primaryType": "Agent",
            "message": {
                "source": "b",           # "b" = testnet; "a" = mainnet
                "connectionId": connection_id,
            },
        }
        signed = self._account.sign_message(encode_typed_data(full_message=typed_data))
        return {"r": to_hex(signed.r), "s": to_hex(signed.s), "v": signed.v}

    def _parse_fills(self, response: dict, order: Order, nonce: int) -> list[Fill]:
        statuses = (response.get("response", {})
                             .get("data", {})
                             .get("statuses", []))
        fills = []
        for status in statuses:
            filled = status.get("filled")
            if not filled:
                continue
            qty = float(filled.get("totalSz", 0))
            px = float(filled.get("avgPx", 0))
            if qty <= 0 or px <= 0:
                continue
            mid = (order.limit_px + px) / 2
            slippage = (px / mid - 1) * 1e4 * (1 if order.side == "buy" else -1)
            fills.append(Fill(
                client_id=order.client_id,
                symbol=order.symbol,
                side=order.side,
                qty=qty,
                px=px,
                fee=qty * px * 0.00045,  # HL testnet default taker fee 0.045%
                ts=nonce,
                slippage_bps=slippage,
            ))
        return fills

    def _post(self, path: str, payload: dict) -> dict:
        url = self.TESTNET_BASE + path
        body = json.dumps(payload).encode()
        req = urllib.request.Request(
            url, data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read())
        except urllib.error.URLError as exc:
            raise HyperliquidTestnetError(f"POST {path} failed: {exc}") from exc

    def _post_info(self, payload: dict) -> dict:
        return self._post("/info", payload)
