#!/usr/bin/env python3
"""G5 gate check: compare testnet positions vs risk_state.json.

Loads HL_TESTNET_PRIVATE_KEY automatically from .env in the repo root
(via python-dotenv). Never pass the key on the command line.

Usage:
    uv run --extra live python scripts/reconcile.py --runtime runtime/live_paper

Exits 0 if positions reconcile (no diffs above tolerance).
Exits 1 on any diff, missing file, or error.

The key must belong to the testnet wallet used during the paper run.
Never run with a mainnet key.
"""
import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except ImportError:
        print("WARNING: python-dotenv not installed; .env not loaded (run with uv run --extra live)", file=sys.stderr)

    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime", required=True, help="Runtime dir (contains risk_state.json)")
    args = parser.parse_args()

    private_key = os.environ.get("HL_TESTNET_PRIVATE_KEY", "")
    if not private_key:
        print("ERROR: HL_TESTNET_PRIVATE_KEY is not set", file=sys.stderr)
        return 1

    from hive_trader.execution.hyperliquid import HyperliquidTestnetVenue
    from hive_trader.execution.reconcile import PositionReconciler

    risk_state_path = Path(args.runtime) / "risk_state.json"

    try:
        venue = HyperliquidTestnetVenue(private_key)
    except Exception as exc:
        print(f"ERROR: failed to initialise venue: {type(exc).__name__}", file=sys.stderr)
        return 1

    rec = PositionReconciler()
    try:
        local = rec.load_local_positions(risk_state_path)
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    try:
        venue_positions = venue.fetch_positions()
    except Exception as exc:
        print(f"ERROR: failed to fetch venue positions: {type(exc).__name__}", file=sys.stderr)
        return 1

    diffs = rec.reconcile(local, venue_positions)

    if not diffs:
        print("OK: positions reconcile (0 diffs)")
        return 0

    print(f"FAIL: {len(diffs)} diff(s) found:")
    for d in diffs:
        print(f"  {d.symbol}: local={d.local_qty:.6f}  venue={d.venue_qty:.6f}  diff={d.abs_diff:.6f}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
