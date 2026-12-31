#!/usr/bin/env python3
"""Record real Hyperliquid mainnet WebSocket messages for use as test fixtures.

Connects to wss://api.hyperliquid.xyz/ws (read-only, no authentication required).
Subscribes to l2Book, trades, and activeAssetCtx for BTC, SOL, and ETH.
Saves the collected messages to tests/fixtures/hl_real_messages.json.

Run once to regenerate fixtures after a HL API format change:
    uv run --extra dev python scripts/record_ws_fixtures.py
"""
import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

WS_URL = "wss://api.hyperliquid.xyz/ws"
COINS = ["BTC", "SOL", "ETH"]
FIXTURE_PATH = ROOT / "tests" / "fixtures" / "hl_real_messages.json"

# Collect at least this many per (channel, coin) before stopping early
_WANT = {
    ("l2Book", "BTC"): 3,
    ("l2Book", "SOL"): 3,
    ("l2Book", "ETH"): 3,
    ("trades", "BTC"): 2,
    ("trades", "SOL"): 2,
    ("trades", "ETH"): 1,
    ("activeAssetCtx", "BTC"): 1,
    ("activeAssetCtx", "SOL"): 1,
    ("activeAssetCtx", "ETH"): 1,
}
_TIMEOUT_S = 45
_MAX_MSGS = 120


def _coin_of(msg: dict) -> str:
    data = msg.get("data", {})
    if isinstance(data, dict):
        return data.get("coin", "")
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0].get("coin", "")
    return ""


async def _record() -> list[dict]:
    import websockets

    messages: list[dict] = []
    seen: dict[tuple, int] = {}
    deadline = time.monotonic() + _TIMEOUT_S

    async with websockets.connect(WS_URL, close_timeout=5, ping_interval=20) as ws:
        for coin in COINS:
            for ch in ("l2Book", "trades", "activeAssetCtx"):
                await ws.send(json.dumps(
                    {"method": "subscribe", "subscription": {"type": ch, "coin": coin}}
                ))

        while time.monotonic() < deadline and len(messages) < _MAX_MSGS:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
            except asyncio.TimeoutError:
                continue
            msg = json.loads(raw)
            channel = msg.get("channel", "")
            coin = _coin_of(msg)

            if channel in ("l2Book", "trades", "activeAssetCtx") and coin:
                messages.append(msg)
                key = (channel, coin)
                seen[key] = seen.get(key, 0) + 1
                pct = sum(min(seen.get(k, 0), v) for k, v in _WANT.items())
                total = sum(_WANT.values())
                print(f"\r  collected {len(messages):3d} msgs  "
                      f"({pct}/{total} required slots filled)", end="", flush=True)

            if all(seen.get(k, 0) >= v for k, v in _WANT.items()):
                print()
                print("  all required slots filled — stopping early")
                break

    print()
    return messages


def main() -> None:
    print(f"Connecting to {WS_URL} ...")
    messages = asyncio.run(_record())

    if not messages:
        print("ERROR: no messages received", file=sys.stderr)
        sys.exit(1)

    # Print summary
    summary: dict[str, int] = {}
    for m in messages:
        key = f"{m.get('channel', '?')}/{_coin_of(m)}"
        summary[key] = summary.get(key, 0) + 1
    print("Received:")
    for k in sorted(summary):
        print(f"  {k}: {summary[k]}")

    FIXTURE_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "_note": (
            "Real Hyperliquid mainnet WS messages. "
            "Regenerate: uv run --extra dev python scripts/record_ws_fixtures.py"
        ),
        "_recorded_at_ms": int(time.time() * 1000),
        "messages": messages,
    }
    FIXTURE_PATH.write_text(json.dumps(payload, indent=2))
    print(f"Wrote {len(messages)} messages → {FIXTURE_PATH.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
