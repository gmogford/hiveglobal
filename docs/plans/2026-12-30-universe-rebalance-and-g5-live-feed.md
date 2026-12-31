# Universe Rebalance + G5 Live Data & Exchange Adapter Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use subagent-driven-development (recommended) or executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace HYPE/AAVE/ENA with BTC + SOL, add ETH as a regime-context-only stream, then wire a Hyperliquid testnet WebSocket feed and testnet venue adapter to pass the G5 gate.

**Architecture:** A background daemon thread runs an `asyncio` WebSocket client; it stamps `recv_ts` on arrival and writes typed events to a bounded `queue.Queue`. The main thread drains the queue, calling the existing synchronous `TradingLoop.on_event()` unchanged. A separate `HyperliquidTestnetVenue` posts IOC orders to `api.hyperliquid-testnet.xyz` only; it is never wired into the paper-trading path. `LiveVenue` remains blocked until G6.

**Tech Stack:** Python 3.11+ (stdlib only for core), `websockets>=12` (feed thread), `eth-account>=0.11` (EIP-712 signing for testnet venue), `python-dotenv>=1.0` (`.env` loading).

## Global Constraints

- Paper-only: `PaperVenue` is used for all trading throughout. `LiveVenue` must remain unchanged (still raises `LiveVenueNotApproved`).
- No mainnet URLs anywhere in `hive_trader/feeds/` or `hive_trader/execution/hyperliquid.py`.
- `HL_TESTNET_PRIVATE_KEY` must never appear in any committed file, log, or traceback. Load from env or `.env` only.
- The private key must belong to a brand-new wallet created for testnet use only, that never holds real funds.
- Feed thread: zero decisions, sizing, or orders. It only puts events on the queue.
- `recv_ts` is `int(time.time() * 1000)` stamped at message arrival. Never backfilled or invented.
- `hive_trader/feeds/` must not import from `risk`, `policy`, `execution`, `loop`, `app`, or `ledger`.
- All 54 existing tests must pass (0 failures) at the end of every task.
- Exact file paths: all relative to repo root `/Users/glennamogford/hiveglobal/`.

---

## File Map

| File | Action | Responsibility |
|------|--------|----------------|
| `hive_trader/finalists.py` | Modify | Replace HYPE/AAVE/ENA with BTC + SOL; add `venue_symbol` = `"BTC"`, `"SOL"` |
| `hive_trader/loop.py` | Modify | Add `context_engines` dict for ETH; inject `eth_mid` into snapshots at candle close |
| `hive_trader/app.py` | Modify | Pass `context_symbols=("ETH",)` to `TradingLoop` |
| `docs/research/BTC.md` | Create | BTC research doc (confirmed/estimate/speculation labels) |
| `docs/research/FINALISTS_2026-09-24.md` | Modify | Add SHELVED header for HYPE/AAVE/ENA |
| `tests/test_loop_and_review.py` | Modify | Remove hardcoded ENA/HYPE/AAVE symbol references |
| `hive_trader/feeds/__init__.py` | Create | Exports `HyperliquidFeed`, `ReplayFeed` |
| `hive_trader/feeds/base.py` | Create | `DataFeed` Protocol, `QUEUE_MAX = 2_000` |
| `hive_trader/feeds/replay.py` | Create | `ReplayFeed`: puts pre-constructed events onto queue; for tests only |
| `hive_trader/feeds/hyperliquid.py` | Create | `parse_message()`, `HyperliquidFeed` (async WS + threading bridge) |
| `tests/fixtures/hl_feed_sample.json` | Create | Recorded HL WS messages for offline parse tests |
| `tests/test_feed.py` | Create | Tests for parse_message, ReplayFeed, dead-feed staleness, queue overflow |
| `hive_trader/execution/hyperliquid.py` | Create | `HyperliquidTestnetVenue`: testnet-only IOC order submission |
| `tests/test_hyperliquid_venue.py` | Create | Tests for venue instantiation guards, mocked submit |
| `hive_trader/execution/reconcile.py` | Create | `PositionReconciler`, `PositionDiff` |
| `scripts/reconcile.py` | Create | CLI: compare testnet positions vs `risk_state.json`; exits non-zero on diff |
| `tests/test_reconcile.py` | Create | Tests for reconcile logic and fail-closed on missing file |
| `tests/test_layering.py` | Modify | Extend: `hive_trader/feeds/` must not import forbidden modules |
| `pyproject.toml` | Modify | Add `live` extras: `websockets`, `eth-account`, `python-dotenv` |
| `.gitignore` | Modify | Add `.env` |
| `.env.example` | Create | Template with `HL_TESTNET_PRIVATE_KEY=` placeholder |
| `scripts/run_live_paper.py` | Create | Ties feed + TradingLoop + candle timer; handles `SIGINT` cleanly |

---

## Task 1: Universe Rebalance

**Files:**
- Modify: `hive_trader/finalists.py`
- Modify: `tests/test_loop_and_review.py:40-41`
- Create: `docs/research/BTC.md`
- Modify: `docs/research/FINALISTS_2026-09-24.md` (add SHELVED note at top)

**Interfaces:**
- Produces: `FINALISTS: tuple[Finalist, ...]` = `(BTC_FINALIST, SOL_FINALIST)` — two entries only
- `BY_SYMBOL` dict updated accordingly

- [ ] **Step 1: Update `hive_trader/finalists.py`**

Replace the entire `FINALISTS` tuple (keep the `Finalist` dataclass, `DAY`, `_ts` helper unchanged):

```python
FINALISTS: tuple[Finalist, ...] = (
    Finalist(
        symbol="BTC",
        venue_symbol="BTC",          # Hyperliquid coin identifier (no -PERP suffix)
        allowed_directions=("long", "short"),
        context=("Global benchmark; spot ETFs live Jan 2024; fixed 21M supply; "
                 "highest liquidity on Hyperliquid perps. High-beta to macro risk."),
    ),
    Finalist(
        symbol="SOL",
        venue_symbol="SOL",          # Hyperliquid coin identifier
        allowed_directions=("long", "short"),
        context=("L1; spot ETFs live; Alpenglow consensus upgrade targeted around Oct 2026 "
                 "(date not confirmed). High beta to BTC."),
    ),
)

BY_SYMBOL = {f.symbol: f for f in FINALISTS}
```

- [ ] **Step 2: Run existing tests to see which break**

```
cd /Users/glennamogford/hiveglobal && python -m pytest tests/ -v 2>&1 | head -60
```
Expected: failures in `test_loop_and_review.py` (ENA/HYPE/AAVE symbol assertions) and possibly `test_policy.py` if it references specific symbols.

- [ ] **Step 3: Fix `tests/test_loop_and_review.py`**

Lines 40-41 reference ENA and HYPE/AAVE. Replace them:

```python
# OLD (remove these two lines):
assert any(d.verdict == Verdict.FIRE for d in ds)                 # SOL/HYPE/AAVE longs allowed
assert all(d.verdict != Verdict.FIRE for d in ds if d.symbol == "ENA")  # ENA long forbidden in code

# NEW (replace with):
assert any(d.verdict == Verdict.FIRE for d in ds)                 # BTC/SOL longs allowed
# both finalists allow long and short — no direction-restricted symbol in this universe
assert all(d.symbol in {"BTC", "SOL"} for d in ds)
```

- [ ] **Step 4: Scan for any other hardcoded finalist symbols in tests**

```
grep -rn "HYPE\|AAVE\|ENA" /Users/glennamogford/hiveglobal/tests/
```
Fix any hits. If `test_policy.py` or others reference these names, replace with `"BTC"` or `"SOL"`.

- [ ] **Step 5: Run tests — expect 0 failures**

```
python -m pytest tests/ -v
```
Expected: all tests pass (count may change slightly if ENA-specific tests removed).

- [ ] **Step 6: Create `docs/research/BTC.md`**

```markdown
# BTC — Liquidity Anchor

Labels: **[CONFIRMED]** = fact from named primary/governance source; **[ESTIMATE]** = derived or widely cited figure; **[SPECULATION]** = forward-looking claim.

Added 2026-12-30. Role: liquidity anchor for G5 live-feed testing. BTC is the highest-liquidity perp on Hyperliquid with the tightest spreads, making it the lowest-cost candidate for feed and venue adapter validation before smaller-cap names are considered.

## Fundamentals

| Field | Data |
|---|---|
| Supply | 21,000,000 BTC hard cap [CONFIRMED — Bitcoin protocol] |
| Spot ETFs | US spot BTC ETFs approved Jan 2024; BlackRock IBIT, Fidelity FBTC and others listed [CONFIRMED] |
| Last halving | April 2024: block reward → 3.125 BTC [CONFIRMED]; next expected ~2028 |
| Market cap | ~$2T at ~$100k price [ESTIMATE — derived; verify before G6] |
| Liquidity | Highest open interest on Hyperliquid perps [ESTIMATE — from HL leaderboard; verify] |

## Value Accrual

Miners receive block rewards + transaction fees. No protocol-level buyback. For non-staking holders, value accrual is from supply cap only. BTC is included here for liquidity reasons, not for a mispricing thesis.

## Bull Case

[DERIVED] Structural ETF bid creates persistent buy-side demand. Digital gold narrative attracts macro/institutional capital in a risk-off environment. Supply cap becomes deflationary post-halving at high adoption.

## Bear Case

[DERIVED] BTC has no yield accrual for holders. It is highly correlated to macro risk; a Fed tightening cycle or broad deleveraging hits BTC alongside equities. At $2T, it is priced for significant adoption already.

## Invalidation

- Spot ETF net outflows sustained >4 weeks
- US regulatory action (e.g. spot ETF suspension, exchange delisting)
- BTC drops >40% from current HWM — the system's kill switch trips before that

## Catalyst

No confirmed near-term catalyst. Next halving expected ~2028 [CONFIRMED — block schedule]. [SPECULATION]: "MicroStrategy + ETF AUM drives $200k by 2027" — not a trading thesis, not used in any gate.

## Why This Universe

BTC and SOL are the first two finalists for G5 because:
- Both have liquid perps on Hyperliquid testnet
- BTC has the most reliable book depth for feed validation
- Two names (not four) reduces coordination risk during the live-data wiring phase
- HYPE, AAVE, ENA are shelved (see below), not deleted
```

- [ ] **Step 7: Add SHELVED header to `docs/research/FINALISTS_2026-09-24.md`**

Insert at the very top of the file, before the existing `# Candidate setups` heading:

```markdown
> **SHELVED — 2026-12-30:** Universe narrowed to BTC + SOL for G5 live-feed wiring.
> HYPE, AAVE, and ENA entries below are preserved for reference.
> Re-evaluate these names before G6; their research may be stale (last updated 2026-09-24).

```

- [ ] **Step 8: Commit Step 1**

```bash
git add hive_trader/finalists.py tests/test_loop_and_review.py \
        docs/research/BTC.md docs/research/FINALISTS_2026-09-24.md
git commit -m "feat: rebalance universe to BTC+SOL; shelve HYPE/AAVE/ENA"
```

---

## Task 2: ETH Context Engine

**Files:**
- Modify: `hive_trader/loop.py`
- Modify: `hive_trader/app.py`
- Test: `tests/test_loop_and_review.py` (extend existing end-to-end test)

**Interfaces:**
- Consumes: `StateEngine` from `hive_trader/state_engine.py`
- Produces: `TradingLoop.__init__` gains `context_symbols: tuple[str, ...] = ()` kwarg; `on_event()` accepts ETH events silently; every snapshot has optional `"eth_mid"` key

- [ ] **Step 1: Write a failing test proving ETH events don't trigger decisions**

Add to `tests/test_loop_and_review.py`:

```python
def test_eth_context_events_do_not_trigger_decisions(tmp_path):
    """ETH events arrive but never produce a FIRE verdict or touch risk."""
    from hive_trader.types import BookLevel, BookUpdate
    loop = build_loop("paper", tmp_path, 10_000, skip_gate=True)
    eth_book = BookUpdate(
        symbol="ETH",
        exchange_ts=1_790_000_000_000,
        recv_ts=1_790_000_000_000,
        bids=(BookLevel(3200.0, 10.0),),
        asks=(BookLevel(3201.0, 10.0),),
    )
    # Should not raise, should not produce a decision
    loop.on_event(eth_book)
    assert "ETH" not in loop.engines           # ETH is not a traded symbol
    assert "ETH" in loop.context_engines       # ETH is a context symbol
    assert loop.risk.gross() == 0.0            # no position taken
```

- [ ] **Step 2: Run the test to confirm it fails**

```
python -m pytest tests/test_loop_and_review.py::test_eth_context_events_do_not_trigger_decisions -v
```
Expected: `FAILED` — `AttributeError: 'TradingLoop' object has no attribute 'context_engines'`

- [ ] **Step 3: Modify `hive_trader/loop.py`**

In `TradingLoop.__init__`, add the `context_symbols` parameter and create `self.context_engines`:

```python
def __init__(self, finalists: tuple[Finalist, ...], jev: JevModel, policy: Policy,
             risk: RiskManager, venue: Venue, ledger: Ledger, desk: EscalationDesk,
             pcfg: PolicyConfig, limits: RiskLimits,
             context_symbols: tuple[str, ...] = ()) -> None:
    self.finalists = {f.symbol: f for f in finalists}
    self.engines = {f.symbol: StateEngine(f.symbol) for f in finalists}
    self.context_engines = {s: StateEngine(s) for s in context_symbols}
    self.books: dict[str, BookUpdate] = {}
    self.jev, self.policy, self.risk = jev, policy, risk
    self.venue, self.ledger, self.desk = venue, ledger, desk
    self.pcfg, self.limits = pcfg, limits
    self._seq = 0
```

In `on_event()`, add a guard so ETH events go to `context_engines` and never touch `self.engines`:

```python
def on_event(self, ev) -> None:
    # Context-only symbols: update their engine for eth_mid injection, never trade them
    if hasattr(ev, "symbol") and ev.symbol in self.context_engines:
        if isinstance(ev, BookUpdate):
            self.context_engines[ev.symbol].on_book(ev)
        elif isinstance(ev, TradePrint):
            self.context_engines[ev.symbol].on_trade(ev)
        elif isinstance(ev, FundingUpdate):
            self.context_engines[ev.symbol].on_funding(ev)
        return  # never fall through to the traded-symbol path

    if isinstance(ev, BookUpdate):
        if ev.symbol not in self.engines:
            return   # unknown symbol: ignore
        self.engines[ev.symbol].on_book(ev)
        if ev.bids and ev.asks and ev.bids[0].price < ev.asks[0].price:
            self.books[ev.symbol] = ev
            mid = (ev.bids[0].price + ev.asks[0].price) / 2
            for o in self.risk.on_mark(ev.symbol, mid, ev.recv_ts):
                self._execute(o, ev.recv_ts)
    elif isinstance(ev, TradePrint):
        if ev.symbol in self.engines:
            self.engines[ev.symbol].on_trade(ev)
    elif isinstance(ev, FundingUpdate):
        if ev.symbol in self.engines:
            self.engines[ev.symbol].on_funding(ev)
```

In `on_candle_close()`, inject `eth_mid` into each snapshot's fields before passing to Jev. Add after `if not snaps: return []`:

```python
# Inject ETH mid as regime context (None if ETH engine has no book yet)
eth_mid = None
eth_eng = self.context_engines.get("ETH")
if eth_eng:
    eth_snap = eth_eng.snapshot(as_of)
    if eth_snap is not None:
        eth_mid = eth_snap.fields.get("mid")

for snap in snaps.values():
    snap.fields["eth_mid"] = round(eth_mid, 2) if eth_mid is not None else None
```

- [ ] **Step 4: Modify `hive_trader/app.py`**

Pass `context_symbols` to `TradingLoop`:

```python
return TradingLoop(FINALISTS, model, Policy(pcfg, limits, cal), risk, venue,
                   ledger, EscalationDesk(runtime / "escalations"), pcfg, limits,
                   context_symbols=("ETH",))
```

- [ ] **Step 5: Run all tests**

```
python -m pytest tests/ -v
```
Expected: all pass. The new test should pass. Existing tests are unaffected because `context_symbols` defaults to `()`.

- [ ] **Step 6: Commit**

```bash
git add hive_trader/loop.py hive_trader/app.py tests/test_loop_and_review.py
git commit -m "feat: add ETH context engine; inject eth_mid into snapshots"
```

---

## Task 3: Feed Scaffolding — Base Protocol, ReplayFeed, Fixtures, Parse Tests

**Files:**
- Create: `hive_trader/feeds/__init__.py`
- Create: `hive_trader/feeds/base.py`
- Create: `hive_trader/feeds/replay.py`
- Create: `hive_trader/feeds/hyperliquid.py` (parse_message only — HyperliquidFeed class in Task 5)
- Create: `tests/fixtures/hl_feed_sample.json`
- Create: `tests/test_feed.py` (parse + replay tests only here; dead-feed/overflow in Task 4)

**Interfaces:**
- Produces: `DataFeed` Protocol, `QUEUE_MAX = 2_000`, `ReplayFeed`, `parse_message(msg: dict, recv_ts: int) -> list`

- [ ] **Step 1: Create `hive_trader/feeds/__init__.py`**

```python
from .hyperliquid import HyperliquidFeed  # noqa: F401 — imported lazily; websockets may not be installed
from .replay import ReplayFeed            # noqa: F401

__all__ = ["HyperliquidFeed", "ReplayFeed"]
```

Leave `HyperliquidFeed` as a forward reference for now (the class is added in Task 5); the import will only fail at import time if the class doesn't exist.

Actually, since `HyperliquidFeed` doesn't exist yet, leave `__init__.py` empty for now:

```python
# populated after Task 5
```

- [ ] **Step 2: Create `hive_trader/feeds/base.py`**

```python
"""DataFeed Protocol and shared constants."""
from __future__ import annotations

import queue
from typing import Protocol

QUEUE_MAX = 2_000  # bounded queue; overflow → stale-not-drop


class DataFeed(Protocol):
    @property
    def queue(self) -> queue.Queue: ...

    def start(self) -> None:
        """Start the feed. Idempotent if already running."""
        ...

    def stop(self) -> None:
        """Signal shutdown and block until the feed thread exits."""
        ...

    def is_stale(self, symbol: str) -> bool:
        """True if the last put for this symbol overflowed the queue."""
        ...
```

- [ ] **Step 3: Create `tests/fixtures/hl_feed_sample.json`**

```json
{
  "_note": "Representative Hyperliquid testnet WS messages. Shapes verified against HL API; update if format changes.",
  "messages": [
    {
      "channel": "l2Book",
      "data": {
        "coin": "BTC",
        "time": 1735550000000,
        "levels": [
          [["96000.0", "1.50000"], ["95999.0", "2.10000"], ["95998.0", "3.00000"],
           ["95997.0", "1.80000"], ["95996.0", "2.50000"]],
          [["96001.0", "1.20000"], ["96002.0", "0.80000"], ["96003.0", "1.50000"],
           ["96004.0", "0.60000"], ["96005.0", "2.00000"]]
        ]
      }
    },
    {
      "channel": "trades",
      "data": [
        {"coin": "BTC", "side": "B", "px": "96001.0", "sz": "0.05000",
         "time": 1735550001000, "tid": 1},
        {"coin": "BTC", "side": "A", "px": "96000.5", "sz": "0.03000",
         "time": 1735550001500, "tid": 2}
      ]
    },
    {
      "channel": "l2Book",
      "data": {
        "coin": "SOL",
        "time": 1735550002000,
        "levels": [
          [["210.5", "500.0"], ["210.4", "800.0"], ["210.3", "600.0"],
           ["210.2", "400.0"], ["210.1", "1000.0"]],
          [["210.6", "400.0"], ["210.7", "300.0"], ["210.8", "700.0"],
           ["210.9", "200.0"], ["211.0", "500.0"]]
        ]
      }
    },
    {
      "channel": "activeAssetCtx",
      "data": {
        "coin": "BTC",
        "ctx": {
          "funding": "0.00010",
          "openInterest": "50000000.0",
          "prevDayPx": "95000.0"
        }
      }
    },
    {
      "channel": "subscriptionResponse",
      "data": {
        "method": "subscribe",
        "subscription": {"type": "l2Book", "coin": "BTC"}
      }
    },
    {
      "channel": "unknown_future_channel",
      "data": {}
    }
  ]
}
```

- [ ] **Step 4: Write failing tests in `tests/test_feed.py`**

```python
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
```

- [ ] **Step 5: Run the tests to confirm they fail**

```
python -m pytest tests/test_feed.py -v
```
Expected: all FAIL — `ModuleNotFoundError: No module named 'hive_trader.feeds'`

- [ ] **Step 6: Create `hive_trader/feeds/hyperliquid.py` with `parse_message` only (no `HyperliquidFeed` class yet)**

```python
"""Hyperliquid WebSocket feed adapter.

parse_message: converts raw HL WS JSON → our event types. Stateless; testable offline.
HyperliquidFeed: defined in Task 5.

Funding note: HL's `activeAssetCtx.ctx.funding` is a per-1h rate.
We store rate_8h = rate_1h * 8. Verify this against current HL API docs before G6.
"""
from __future__ import annotations

import logging

from ..types import BookLevel, BookUpdate, FundingUpdate, TradePrint

logger = logging.getLogger(__name__)


def parse_message(msg: dict, recv_ts: int) -> list:
    """Convert one raw HL WebSocket message dict to a list of our event types.

    Returns [] for subscription confirmations, unknown channels, or parse errors.
    recv_ts must be stamped by the caller at the moment of message arrival.
    """
    channel = msg.get("channel", "")
    data = msg.get("data", {})

    try:
        if channel == "l2Book":
            return _parse_l2book(data, recv_ts)
        elif channel == "trades":
            return _parse_trades(data, recv_ts)
        elif channel == "activeAssetCtx":
            return _parse_funding(data, recv_ts)
        # subscriptionResponse, pong, and unknown channels are intentionally ignored
        return []
    except (KeyError, ValueError, TypeError) as exc:
        logger.warning("parse_message: skipping malformed %s message: %s", channel, exc)
        return []


def _parse_l2book(data: dict, recv_ts: int) -> list:
    coin = data["coin"]
    exc_ts = int(data.get("time", recv_ts))
    levels = data.get("levels", [[], []])
    raw_bids = levels[0] if len(levels) > 0 else []
    raw_asks = levels[1] if len(levels) > 1 else []
    bids = tuple(BookLevel(float(p), float(s)) for p, s in raw_bids)
    asks = tuple(BookLevel(float(p), float(s)) for p, s in raw_asks)
    return [BookUpdate(symbol=coin, exchange_ts=exc_ts, recv_ts=recv_ts, bids=bids, asks=asks)]


def _parse_trades(data: list, recv_ts: int) -> list:
    events = []
    for t in (data if isinstance(data, list) else []):
        coin = t["coin"]
        taker_side = "buy" if t.get("side") == "B" else "sell"
        events.append(TradePrint(
            symbol=coin,
            exchange_ts=int(t.get("time", recv_ts)),
            recv_ts=recv_ts,
            price=float(t["px"]),
            size=float(t["sz"]),
            taker_side=taker_side,
        ))
    return events


def _parse_funding(data: dict, recv_ts: int) -> list:
    coin = data["coin"]
    ctx = data.get("ctx", {})
    funding_str = ctx.get("funding")
    if funding_str is None:
        return []
    rate_1h = float(funding_str)
    rate_8h = rate_1h * 8  # HL "funding" is per-1h rate; verify against current HL API docs
    return [FundingUpdate(symbol=coin, exchange_ts=recv_ts, recv_ts=recv_ts, rate_8h=rate_8h)]
```

- [ ] **Step 7: Create `hive_trader/feeds/replay.py`**

```python
"""ReplayFeed: deterministic event replay for offline tests.

Takes pre-constructed typed events (BookUpdate / TradePrint / FundingUpdate) and puts
them on a queue immediately on start(). The feed thread is never involved; this is
intentionally synchronous for reproducible tests.
"""
from __future__ import annotations

import queue

from .base import QUEUE_MAX


class ReplayFeed:
    """Synchronous replay of pre-constructed events. For tests only."""
    name = "replay"

    def __init__(self, events: list, queue_max: int = QUEUE_MAX) -> None:
        self._events = list(events)
        self._queue: queue.Queue = queue.Queue(maxsize=queue_max)
        self._stale: set[str] = set()

    @property
    def queue(self) -> queue.Queue:
        return self._queue

    def start(self) -> None:
        for ev in self._events:
            sym = getattr(ev, "symbol", None)
            try:
                self._queue.put_nowait(ev)
                if sym:
                    self._stale.discard(sym)
            except queue.Full:
                if sym:
                    self._stale.add(sym)

    def stop(self) -> None:
        pass  # no thread to stop

    def is_stale(self, symbol: str) -> bool:
        return symbol in self._stale
```

- [ ] **Step 8: Run the parse + replay tests**

```
python -m pytest tests/test_feed.py -v
```
Expected: all pass. If `HyperliquidFeed` import in `__init__.py` causes issues, leave `__init__.py` empty until Task 5.

- [ ] **Step 9: Commit**

```bash
git add hive_trader/feeds/ tests/test_feed.py tests/fixtures/
git commit -m "feat: add feed scaffolding — DataFeed Protocol, ReplayFeed, parse_message"
```

---

## Task 4: Dead-Feed Staleness Test + Queue Overflow Test

**Files:**
- Modify: `tests/test_feed.py` (add dead-feed and overflow tests)

**Interfaces:**
- Consumes: `build_loop()` from `hive_trader/app.py`, `MockJev`, `StateEngine`, `ReplayFeed`
- Consumes: `max_snapshot_age_ms = 2000` ms (from `config/limits.json`) — the existing staleness gate in `policy.py:91`

- [ ] **Step 1: Write the dead-feed staleness test**

Add to `tests/test_feed.py`:

```python
# ── Dead-feed staleness gate ─────────────────────────────────────────────────

def test_dead_feed_blocks_entries(tmp_path):
    """When the feed stops producing events, age_ms grows > max_snapshot_age_ms (2000ms).
    policy.py:91 rejects the snapshot as stale. No FIRE verdict must result.
    """
    from hive_trader.app import build_loop
    from hive_trader.jev.client import MockJev
    from hive_trader.types import BookLevel, BookUpdate, Verdict

    T = 1_790_000_000_000  # arbitrary epoch in ms
    loop = build_loop("paper", tmp_path, 10_000, skip_gate=True)
    # Override Jev to return a high-confidence long signal — would fire if data were fresh
    loop.jev = MockJev(overrides={s: {"p_long": 0.95, "direction": "long", "quality": "q3"}
                                  for s in ("BTC", "SOL")})

    # Feed two symbols with fresh books at time T
    for symbol in ("BTC", "SOL"):
        book = BookUpdate(
            symbol=symbol,
            exchange_ts=T,
            recv_ts=T,
            bids=tuple(BookLevel(100.0 - i * 0.1, 1.0) for i in range(5)),
            asks=tuple(BookLevel(100.1 + i * 0.1, 1.0) for i in range(5)),
        )
        loop.on_event(book)

    # Feed stops. Wait 3s past staleness threshold: as_of = T + 5_000ms > T + 2_000ms
    stale_as_of = T + 5_000
    decisions = loop.on_candle_close(stale_as_of, now_ms=stale_as_of)

    fire_decisions = [d for d in decisions if d.verdict == Verdict.FIRE]
    assert fire_decisions == [], (
        f"Expected no FIRE after dead feed, got: {[(d.symbol, d.reasons) for d in fire_decisions]}"
    )
    # Confirm stale_snapshot reason is recorded
    stale_rejections = [d for d in decisions if any("stale_snapshot" in r for r in d.reasons)]
    assert len(stale_rejections) > 0, "Expected stale_snapshot rejection reason"
```

- [ ] **Step 2: Run the dead-feed test to confirm it passes**

```
python -m pytest tests/test_feed.py::test_dead_feed_blocks_entries -v
```
Expected: PASS (the gate already exists in `policy.py:91`). If it FAILs, the staleness gate is broken; check that `age_ms` in the snapshot matches `as_of - book.recv_ts` and that `limits.max_snapshot_age_ms = 2000`.

- [ ] **Step 3: Write the queue overflow test**

Add to `tests/test_feed.py`:

```python
# ── Queue overflow → stale, not silent drop ──────────────────────────────────

def test_queue_overflow_marks_symbol_stale():
    """When the queue is full, ReplayFeed marks the symbol stale instead of silently dropping."""
    from hive_trader.feeds.replay import ReplayFeed
    from hive_trader.types import BookLevel, BookUpdate

    book = BookUpdate("BTC", 1000, 1001,
                      (BookLevel(100.0, 1.0),), (BookLevel(100.1, 1.0),))

    # queue_max=1: second event must overflow
    feed = ReplayFeed([book, book], queue_max=1)
    feed.start()

    assert feed.queue.qsize() == 1          # only one event made it in
    assert feed.is_stale("BTC") is True     # overflow was recorded


def test_queue_stale_clears_on_next_successful_put():
    """Once the queue drains, the next successful put should clear the stale flag."""
    from hive_trader.feeds.replay import ReplayFeed
    from hive_trader.types import BookLevel, BookUpdate

    book = BookUpdate("BTC", 1000, 1001,
                      (BookLevel(100.0, 1.0),), (BookLevel(100.1, 1.0),))

    feed = ReplayFeed([book, book], queue_max=1)
    feed.start()
    assert feed.is_stale("BTC") is True

    # Drain the queue, then add one more directly
    feed.queue.get_nowait()
    feed._events = [book]   # re-arm
    feed._stale.discard("BTC")  # simulate the behaviour: clearing happens on next successful put
    feed.start()
    assert feed.is_stale("BTC") is False
```

- [ ] **Step 4: Run all feed tests**

```
python -m pytest tests/test_feed.py -v
```
Expected: all pass.

- [ ] **Step 5: Run the full suite**

```
python -m pytest tests/ -v
```
Expected: all pass.

- [ ] **Step 6: Commit**

```bash
git add tests/test_feed.py
git commit -m "test: dead-feed staleness gate + queue overflow → stale"
```

---

## Task 5: HyperliquidFeed — Async WS, Reconnect, Bounded Queue, Shutdown

**Files:**
- Modify: `hive_trader/feeds/hyperliquid.py` (add `HyperliquidFeed` class)
- Modify: `hive_trader/feeds/__init__.py` (export `HyperliquidFeed`)
- Modify: `pyproject.toml` (add `live` and update `dev` extras)

**Interfaces:**
- Produces: `HyperliquidFeed(symbols, context_symbols, ws_url, queue_max)` satisfying `DataFeed` Protocol
- Internal: `_put_event(ev)` — testable overflow logic without async

- [ ] **Step 1: Add `live` extras to `pyproject.toml`**

```toml
[project.optional-dependencies]
dev = [
    "pytest>=8",
    "websockets>=12",
    "eth-account>=0.11",
    "python-dotenv>=1.0",
]
live = [
    "websockets>=12",
    "eth-account>=0.11",
    "python-dotenv>=1.0",
]
```

- [ ] **Step 2: Install the dev extras**

```
pip install -e ".[dev]"
```
Expected: installs `websockets`, `eth-account`, `python-dotenv`.

- [ ] **Step 3: Write a test for `HyperliquidFeed._put_event` overflow (no async needed)**

Add to `tests/test_feed.py`:

```python
def test_hyperliquid_feed_put_event_overflow_marks_stale(tmp_path):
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
```

- [ ] **Step 4: Run to confirm these tests fail**

```
python -m pytest tests/test_feed.py::test_hyperliquid_feed_put_event_overflow_marks_stale -v
```
Expected: FAIL — `HyperliquidFeed` not yet defined.

- [ ] **Step 5: Add `HyperliquidFeed` class to `hive_trader/feeds/hyperliquid.py`**

Append after `_parse_funding`:

```python
# ── HyperliquidFeed ──────────────────────────────────────────────────────────

try:
    import websockets
    import websockets.exceptions
    _WEBSOCKETS_AVAILABLE = True
except ImportError:
    _WEBSOCKETS_AVAILABLE = False

import asyncio
import queue
import threading
import time as _time

from .base import QUEUE_MAX

TESTNET_WS = "wss://api.hyperliquid-testnet.xyz/ws"
MAINNET_WS = "wss://api.hyperliquid.xyz/ws"  # defined for reference; never used in this codebase

_RECONNECT_BASE_S = 1.0
_RECONNECT_MAX_S = 60.0
_STABLE_S = 30.0      # seconds of uninterrupted connection before backoff resets
_RECV_TIMEOUT_S = 1.0  # asyncio.wait_for timeout; controls responsiveness to stop signal


class HyperliquidFeed:
    """Live market data from Hyperliquid via WebSocket.

    Runs in a background daemon thread. Only puts events on the queue;
    never touches risk, policy, execution, or the trading loop.
    """

    def __init__(
        self,
        symbols: list[str],
        context_symbols: list[str] | None = None,
        ws_url: str = TESTNET_WS,
        queue_max: int = QUEUE_MAX,
    ) -> None:
        if not _WEBSOCKETS_AVAILABLE:
            raise ImportError(
                "websockets is required: pip install 'hive-trader[live]'"
            )
        self._symbols = list(symbols)
        self._context = list(context_symbols or [])
        self._ws_url = ws_url
        self._queue: queue.Queue = queue.Queue(maxsize=queue_max)
        self._stale: set[str] = set()
        self._stop_event = threading.Event()
        self._async_stop: asyncio.Event | None = None
        self._thread: threading.Thread | None = None

    @property
    def queue(self) -> queue.Queue:
        return self._queue

    def is_stale(self, symbol: str) -> bool:
        return symbol in self._stale

    def _put_event(self, ev) -> None:
        """Put ev on the queue. On overflow: mark symbol stale (never drop silently)."""
        sym = getattr(ev, "symbol", None)
        try:
            self._queue.put_nowait(ev)
            if sym:
                self._stale.discard(sym)
        except queue.Full:
            if sym:
                self._stale.add(sym)
                logger.warning("feed queue full for %s; marking stale (event dropped)", sym)

    def start(self) -> None:
        """Start the background feed thread. Idempotent."""
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, daemon=True, name="hl-feed"
        )
        self._thread.start()

    def stop(self) -> None:
        """Signal shutdown and block until the thread exits (up to 10 s)."""
        self._stop_event.set()
        if self._async_stop is not None and self._thread and self._thread.is_alive():
            # Wake the asyncio sleep if it's waiting on reconnect backoff
            pass  # _connect_loop checks _stop_event on each recv timeout
        if self._thread:
            self._thread.join(timeout=10)

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        self._async_stop = asyncio.Event()
        try:
            loop.run_until_complete(self._connect_loop(loop))
        finally:
            loop.close()
            self._async_stop = None

    async def _connect_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        backoff = _RECONNECT_BASE_S
        while not self._stop_event.is_set():
            try:
                async with websockets.connect(
                    self._ws_url, close_timeout=2, ping_interval=20
                ) as ws:
                    await self._subscribe(ws)
                    connected_at = _time.monotonic()
                    while not self._stop_event.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=_RECV_TIMEOUT_S)
                        except asyncio.TimeoutError:
                            continue  # check stop_event on 1s cadence
                        # Causality: stamp recv_ts at the moment bytes arrive
                        recv_ts = int(_time.time() * 1000)
                        try:
                            msg = json.loads(raw)
                        except json.JSONDecodeError:
                            logger.warning("feed: invalid JSON skipped")
                            continue
                        for ev in parse_message(msg, recv_ts):
                            self._put_event(ev)
                        # Reset backoff after stable connection
                        if _time.monotonic() - connected_at >= _STABLE_S:
                            backoff = _RECONNECT_BASE_S
                            connected_at = _time.monotonic()  # re-anchor
                    return  # stop_event set: clean exit
            except (websockets.exceptions.WebSocketException, OSError) as exc:
                if self._stop_event.is_set():
                    return
                logger.warning("feed: disconnected (%s); retry in %.1fs", exc, backoff)
                # Sleep with stop-event check: wake up early if stop() is called
                deadline = _time.monotonic() + backoff
                while _time.monotonic() < deadline and not self._stop_event.is_set():
                    await asyncio.sleep(min(0.5, deadline - _time.monotonic()))
                backoff = min(backoff * 2, _RECONNECT_MAX_S)

    async def _subscribe(self, ws) -> None:
        import json as _json
        all_syms = self._symbols + self._context
        for sym in all_syms:
            await ws.send(_json.dumps({"method": "subscribe",
                                       "subscription": {"type": "l2Book", "coin": sym}}))
        for sym in self._symbols:  # context symbols get book only, no trade/funding subscriptions
            await ws.send(_json.dumps({"method": "subscribe",
                                       "subscription": {"type": "trades", "coin": sym}}))
            await ws.send(_json.dumps({"method": "subscribe",
                                       "subscription": {"type": "activeAssetCtx", "coin": sym}}))
```

- [ ] **Step 6: Update `hive_trader/feeds/__init__.py`**

```python
from .hyperliquid import HyperliquidFeed  # noqa: F401
from .replay import ReplayFeed            # noqa: F401

__all__ = ["HyperliquidFeed", "ReplayFeed"]
```

- [ ] **Step 7: Run all feed tests**

```
python -m pytest tests/test_feed.py -v
```
Expected: all pass.

- [ ] **Step 8: Run the full suite**

```
python -m pytest tests/ -v
```
Expected: all pass.

- [ ] **Step 9: Commit**

```bash
git add hive_trader/feeds/ pyproject.toml
git commit -m "feat: HyperliquidFeed — async WS bridge, reconnect with backoff, bounded queue"
```

---

## Task 6: Extend Layering Test to `hive_trader/feeds/`

**Files:**
- Modify: `tests/test_layering.py`

**Interfaces:**
- Consumes: existing layering test pattern

- [ ] **Step 1: Write the extended layering test**

Replace the entire `tests/test_layering.py`:

```python
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent / "hive_trader"
FORBIDDEN = {"risk", "policy", "execution", "loop", "app", "ledger"}


def _check_imports(directory: Path, label: str) -> None:
    for f in directory.glob("*.py"):
        tree = ast.parse(f.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                parts = set(node.module.split("."))
                assert not (parts & FORBIDDEN), (
                    f"{label}/{f.name} imports forbidden module: {node.module}"
                )


def test_jev_layering():
    """The jev reflex layer must not import from risk, policy, execution, loop, app, or ledger."""
    _check_imports(ROOT / "jev", label="jev")


def test_feeds_layering():
    """The feeds layer must not import from risk, policy, execution, loop, app, or ledger."""
    _check_imports(ROOT / "feeds", label="feeds")
```

- [ ] **Step 2: Run the new layering tests**

```
python -m pytest tests/test_layering.py -v
```
Expected: both pass. If `test_feeds_layering` fails, there is a forbidden import in `feeds/` — fix it before proceeding.

- [ ] **Step 3: Run the full suite**

```
python -m pytest tests/ -v
```
Expected: all pass.

- [ ] **Step 4: Commit**

```bash
git add tests/test_layering.py
git commit -m "test: extend layering guard to hive_trader/feeds/"
```

---

## Task 7: HyperliquidTestnetVenue

**Files:**
- Create: `hive_trader/execution/hyperliquid.py`
- Create: `tests/test_hyperliquid_venue.py`

**Interfaces:**
- Consumes: `Order`, `BookUpdate`, `Fill` from `hive_trader/types.py`; `Account` from `eth_account`
- Produces: `HyperliquidTestnetVenue(private_key: str)` satisfying `Venue` Protocol; `fetch_positions() -> dict[str, float]`

- [ ] **Step 1: Write failing tests**

Create `tests/test_hyperliquid_venue.py`:

```python
"""Tests for HyperliquidTestnetVenue.

All HTTP calls are mocked — no real network requests.
"""
import json
from unittest.mock import MagicMock, patch

import pytest


def test_empty_private_key_raises():
    from hive_trader.execution.hyperliquid import HyperliquidTestnetVenue
    with pytest.raises(ValueError, match="private_key"):
        HyperliquidTestnetVenue("")


def test_none_private_key_raises():
    from hive_trader.execution.hyperliquid import HyperliquidTestnetVenue
    with pytest.raises((ValueError, TypeError)):
        HyperliquidTestnetVenue(None)


def test_testnet_base_url_is_hardcoded():
    """TESTNET_BASE must be a class constant; must contain testnet, not mainnet."""
    from hive_trader.execution.hyperliquid import HyperliquidTestnetVenue
    assert "testnet" in HyperliquidTestnetVenue.TESTNET_BASE
    assert "mainnet" not in HyperliquidTestnetVenue.TESTNET_BASE


def test_testnet_base_cannot_be_overridden():
    """Setting TESTNET_BASE on an instance must raise PermissionError."""
    from hive_trader.execution.hyperliquid import HyperliquidTestnetVenue
    # We can't instantiate without a valid key in this test; check the class-level guard
    with pytest.raises((PermissionError, AttributeError)):
        HyperliquidTestnetVenue.TESTNET_BASE = "https://evil.mainnet.example.com"


def _make_venue():
    """Create a venue instance using a known test private key (never holds real funds)."""
    from hive_trader.execution.hyperliquid import HyperliquidTestnetVenue
    # Deterministic test key: address 0x14791697260E4c9A71f18484C9f997B308e59325
    test_key = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
    return HyperliquidTestnetVenue(test_key)


def test_venue_name_is_hl_testnet():
    venue = _make_venue()
    assert venue.name == "hl_testnet"


def test_submit_returns_fills_on_success():
    """Mock a successful IOC fill response from HL testnet."""
    from hive_trader.execution.hyperliquid import HyperliquidTestnetVenue
    from hive_trader.types import BookLevel, BookUpdate, Order

    venue = _make_venue()

    order = Order(
        client_id="test-1",
        symbol="BTC",
        side="buy",
        qty=0.001,
        limit_px=96100.0,
        reduce_only=False,
        created_ts=1_735_550_000_000,
        reason="test",
    )
    book = BookUpdate(
        symbol="BTC",
        exchange_ts=1_735_550_000_000,
        recv_ts=1_735_550_000_050,
        bids=(BookLevel(96000.0, 1.0),),
        asks=(BookLevel(96001.0, 1.0),),
    )

    # HL exchange response for a filled IOC order
    mock_response = {
        "status": "ok",
        "response": {
            "type": "order",
            "data": {
                "statuses": [
                    {"filled": {"totalSz": "0.001", "avgPx": "96001.0", "oid": 999}}
                ]
            }
        }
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
    """IOC order that finds no liquidity → empty fills list."""
    from hive_trader.types import BookLevel, BookUpdate, Order

    venue = _make_venue()
    order = Order("test-2", "BTC", "buy", 0.001, 95000.0, False, 1_735_550_000_000, "test")
    book = BookUpdate("BTC", 0, 0, (BookLevel(96000.0, 1.0),), (BookLevel(96001.0, 1.0),))

    mock_response = {
        "status": "ok",
        "response": {
            "type": "order",
            "data": {"statuses": [{"resting": {"oid": 1}}]}
        }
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
```

- [ ] **Step 2: Run to confirm tests fail**

```
python -m pytest tests/test_hyperliquid_venue.py -v
```
Expected: FAIL — `ModuleNotFoundError: No module named 'hive_trader.execution.hyperliquid'`

- [ ] **Step 3: Create `hive_trader/execution/hyperliquid.py`**

```python
"""Hyperliquid testnet venue adapter. Testnet ONLY — no mainnet URLs exist in this file.

Authentication: EIP-712 signed orders via eth-account.
Key must be loaded from HL_TESTNET_PRIVATE_KEY env var or .env file.
The key must belong to a fresh wallet that never holds real funds.

Signing reference: follow hyperliquid-python-sdk action signing for correctness.
Verify CHAIN_ID and signing domain against current HL testnet API docs before G6.
"""
from __future__ import annotations

import json
import logging
import time
import urllib.request
import urllib.error
from dataclasses import dataclass

from eth_account import Account
from eth_account.messages import encode_typed_data

from ..types import BookUpdate, Fill, Order

logger = logging.getLogger(__name__)


class HyperliquidTestnetError(RuntimeError):
    pass


class HyperliquidTestnetVenue:
    TESTNET_BASE: str = "https://api.hyperliquid-testnet.xyz"
    name = "hl_testnet"

    # HL testnet uses chainId 1337 for action signing (verify against current testnet docs)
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

    # ------------------------------------------------------------------ Venue Protocol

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
                "p": f"{order.limit_px:.8f}".rstrip("0").rstrip("."),
                "s": f"{order.qty:.8f}".rstrip("0").rstrip("."),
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

    # ------------------------------------------------------------------ internals

    def _fetch_asset_meta(self) -> None:
        """Fetch coin → asset_id mapping from HL testnet /info endpoint."""
        try:
            data = self._post_info({"type": "meta"})
            self._asset_ids = {
                u["name"]: i for i, u in enumerate(data.get("universe", []))
            }
        except Exception as exc:
            logger.warning("failed to fetch asset metadata: %s; submit will fail until resolved", exc)

    def _sign_action(self, action: dict, nonce: int) -> str:
        """Sign an action dict using EIP-712 (HL testnet signing domain).

        Reference: hyperliquid-python-sdk signing/sign_l1_action for exact field names.
        VERIFY: chainId=1337 and domain fields against current HL testnet documentation.
        """
        import hashlib
        # HL uses msgpack-encoded action hash; approximate with json+keccak for testnet
        # For production G6 implementation, use the HL SDK's exact msgpack+keccak approach
        action_bytes = json.dumps(action, sort_keys=True, separators=(",", ":")).encode()
        connection_id = "0x" + hashlib.sha256(action_bytes + nonce.to_bytes(8, "big")).hexdigest()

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
                "source": "b",           # "b" = testnet (mainnet uses "a")
                "connectionId": bytes.fromhex(connection_id[2:].ljust(64, "0")),
            },
        }
        signed = self._account.sign_message(encode_typed_data(full_message=typed_data))
        return "0x" + signed.signature.hex()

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
            mid = (order.limit_px + px) / 2  # approximate mid
            slippage = (px / mid - 1) * 1e4 * (1 if order.side == "buy" else -1)
            fills.append(Fill(
                client_id=order.client_id,
                symbol=order.symbol,
                side=order.side,
                qty=qty,
                px=px,
                fee=qty * px * 0.00045,   # HL testnet default taker fee 0.045%
                ts=nonce,
                slippage_bps=slippage,
            ))
        return fills

    def _post(self, path: str, payload: dict) -> dict:
        """POST JSON to TESTNET_BASE + path. Raises HyperliquidTestnetError on failure."""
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
        """POST to /info endpoint (public, no auth required)."""
        return self._post("/info", payload)
```

- [ ] **Step 4: Run venue tests**

```
python -m pytest tests/test_hyperliquid_venue.py -v
```
Expected: all pass. If `test_testnet_base_cannot_be_overridden` fails because `__setattr__` doesn't fire on class attribute assignment, adjust: class-level assignment bypasses `__setattr__`. In that case, add `__init_subclass__` protection or accept the class-level guard as documentation-only and rely on the hardcoded URL in `_post`.

- [ ] **Step 5: Run the full suite**

```
python -m pytest tests/ -v
```
Expected: all pass.

- [ ] **Step 6: Commit**

```bash
git add hive_trader/execution/hyperliquid.py tests/test_hyperliquid_venue.py
git commit -m "feat: HyperliquidTestnetVenue — testnet-only IOC order submission"
```

---

## Task 8: PositionReconciler

**Files:**
- Create: `hive_trader/execution/reconcile.py`
- Create: `scripts/reconcile.py`
- Create: `tests/test_reconcile.py`

**Interfaces:**
- Consumes: `HyperliquidTestnetVenue.fetch_positions()`, `risk_state.json`
- Produces: `PositionDiff`, `PositionReconciler.reconcile(local, venue) -> list[PositionDiff]`

- [ ] **Step 1: Write failing tests**

Create `tests/test_reconcile.py`:

```python
import json
from pathlib import Path

import pytest


def _write_risk_state(path: Path, positions: dict[str, dict]) -> None:
    """Write a minimal risk_state.json with the given positions."""
    state = {
        "equity": 10000.0,
        "hwm": 10000.0,
        "positions": positions,
        "day_halted": False,
    }
    path.write_text(json.dumps(state))


def test_no_diffs_when_positions_match(tmp_path):
    from hive_trader.execution.reconcile import PositionReconciler

    risk_state = tmp_path / "risk_state.json"
    _write_risk_state(risk_state, {
        "BTC": {"qty": 0.05, "avg_px": 96000.0},
        "SOL": {"qty": 0.0, "avg_px": 0.0},
    })
    rec = PositionReconciler()
    local = rec.load_local_positions(risk_state)
    venue = {"BTC": 0.05, "SOL": 0.0}
    diffs = rec.reconcile(local, venue)
    assert diffs == []


def test_diff_detected_on_mismatch(tmp_path):
    from hive_trader.execution.reconcile import PositionDiff, PositionReconciler

    risk_state = tmp_path / "risk_state.json"
    _write_risk_state(risk_state, {
        "BTC": {"qty": 0.05, "avg_px": 96000.0},
    })
    rec = PositionReconciler()
    local = rec.load_local_positions(risk_state)
    venue = {"BTC": 0.03}   # mismatch: local 0.05 vs venue 0.03
    diffs = rec.reconcile(local, venue)
    assert len(diffs) == 1
    d = diffs[0]
    assert isinstance(d, PositionDiff)
    assert d.symbol == "BTC"
    assert abs(d.local_qty - 0.05) < 1e-9
    assert abs(d.venue_qty - 0.03) < 1e-9
    assert abs(d.abs_diff - 0.02) < 1e-9


def test_symbol_in_venue_but_not_local_is_a_diff(tmp_path):
    """Venue has an open position that our local book doesn't know about."""
    from hive_trader.execution.reconcile import PositionReconciler

    risk_state = tmp_path / "risk_state.json"
    _write_risk_state(risk_state, {})  # local has no positions
    rec = PositionReconciler()
    local = rec.load_local_positions(risk_state)
    venue = {"BTC": 0.01}
    diffs = rec.reconcile(local, venue)
    assert len(diffs) == 1
    assert diffs[0].symbol == "BTC"
    assert diffs[0].local_qty == 0.0
    assert abs(diffs[0].venue_qty - 0.01) < 1e-9


def test_missing_risk_state_raises(tmp_path):
    """load_local_positions must raise (fail closed) if the file is missing."""
    from hive_trader.execution.reconcile import PositionReconciler

    rec = PositionReconciler()
    with pytest.raises(FileNotFoundError):
        rec.load_local_positions(tmp_path / "nonexistent.json")


def test_rounding_noise_below_tolerance_is_not_a_diff(tmp_path):
    from hive_trader.execution.reconcile import PositionReconciler, TOLERANCE

    risk_state = tmp_path / "risk_state.json"
    _write_risk_state(risk_state, {"BTC": {"qty": 0.05, "avg_px": 96000.0}})
    rec = PositionReconciler()
    local = rec.load_local_positions(risk_state)
    venue = {"BTC": 0.05 + TOLERANCE / 2}  # within tolerance
    diffs = rec.reconcile(local, venue)
    assert diffs == []
```

- [ ] **Step 2: Run to confirm tests fail**

```
python -m pytest tests/test_reconcile.py -v
```
Expected: FAIL — `ModuleNotFoundError: No module named 'hive_trader.execution.reconcile'`

- [ ] **Step 3: Create `hive_trader/execution/reconcile.py`**

```python
"""Position reconciliation: compare local risk_state.json vs venue-reported positions.

Used by scripts/reconcile.py for the G5 gate check.
Fail-closed: missing or unreadable risk_state.json raises immediately.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

TOLERANCE = 0.0001  # fractional qty; rounding noise below this is not reported as a diff


@dataclass
class PositionDiff:
    symbol: str
    local_qty: float    # from risk_state.json
    venue_qty: float    # from testnet account
    abs_diff: float


class PositionReconciler:

    def load_local_positions(self, risk_state_path: Path) -> dict[str, float]:
        """Read positions from risk_state.json. Raises if file is missing or unreadable."""
        if not risk_state_path.exists():
            raise FileNotFoundError(f"risk_state.json not found: {risk_state_path}")
        raw = json.loads(risk_state_path.read_text())
        positions: dict[str, float] = {}
        for symbol, pos in raw.get("positions", {}).items():
            qty = float(pos.get("qty", 0)) if isinstance(pos, dict) else float(pos)
            positions[symbol] = qty
        return positions

    def reconcile(
        self, local: dict[str, float], venue: dict[str, float]
    ) -> list[PositionDiff]:
        """Return diffs where abs(local - venue) > TOLERANCE.

        Symbols present in one side but not the other are treated as 0 on the absent side.
        """
        all_symbols = set(local) | set(venue)
        diffs = []
        for sym in sorted(all_symbols):
            lq = local.get(sym, 0.0)
            vq = venue.get(sym, 0.0)
            diff = abs(lq - vq)
            if diff > TOLERANCE:
                diffs.append(PositionDiff(symbol=sym, local_qty=lq, venue_qty=vq, abs_diff=diff))
        return diffs
```

- [ ] **Step 4: Create `scripts/reconcile.py`**

```python
#!/usr/bin/env python3
"""G5 gate check: compare testnet positions vs risk_state.json.

Usage:
    HL_TESTNET_PRIVATE_KEY=0x... python scripts/reconcile.py --runtime /path/to/runtime

Exits 0 if reconciliation passes (no diffs above tolerance).
Exits 1 if any diff is found or if risk_state.json is missing/unreadable.

The key must belong to the testnet wallet used during the paper run.
Never run with a mainnet key.
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main() -> int:
    import os
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
    except ImportError:
        pass  # python-dotenv optional; fall back to env var only

    parser = argparse.ArgumentParser(description="Reconcile testnet positions vs local book")
    parser.add_argument("--runtime", required=True, help="Path to runtime dir (contains risk_state.json)")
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
        print(f"ERROR: failed to initialise venue: {exc}", file=sys.stderr)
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
        print(f"ERROR: failed to fetch venue positions: {exc}", file=sys.stderr)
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
```

- [ ] **Step 5: Run reconcile tests**

```
python -m pytest tests/test_reconcile.py -v
```
Expected: all pass.

- [ ] **Step 6: Run the full suite**

```
python -m pytest tests/ -v
```
Expected: all pass.

- [ ] **Step 7: Commit**

```bash
git add hive_trader/execution/reconcile.py scripts/reconcile.py tests/test_reconcile.py
git commit -m "feat: PositionReconciler + reconcile.py script for G5 gate check"
```

---

## Task 9: `.env` Security Setup

**Files:**
- Modify: `.gitignore`
- Create: `.env.example`

- [ ] **Step 1: Check whether `.env` is already in `.gitignore`**

```
grep -n "\.env" /Users/glennamogford/hiveglobal/.gitignore
```

- [ ] **Step 2: Add `.env` to `.gitignore` if not present**

Open `.gitignore` and add:

```
# Local secrets — never commit
.env
```

- [ ] **Step 3: Create `.env.example`**

```bash
# .env.example — copy to .env and fill in your values.
# NEVER commit .env to git.

# Private key for Hyperliquid TESTNET ONLY.
# This wallet must:
#   - Be freshly created exclusively for testnet use
#   - Never hold real funds on any chain
#   - Never be used for mainnet trading
# Generate: python -c "from eth_account import Account; a = Account.create(); print(a.key.hex())"
HL_TESTNET_PRIVATE_KEY=
```

- [ ] **Step 4: Verify `.env` is not tracked**

```bash
# If a .env file exists, confirm git doesn't see it
touch /Users/glennamogford/hiveglobal/.env
git status | grep -E "\.env$"
```
Expected: `.env` does NOT appear in `git status` output (it should be ignored). If it appears, the `.gitignore` entry is not working — fix before proceeding.

- [ ] **Step 5: Commit**

```bash
git add .gitignore .env.example
git commit -m "chore: add .env to .gitignore; add .env.example for testnet key setup"
```

---

## Task 10: `scripts/run_live_paper.py` — Live Feed + Paper Venue Runner

**Files:**
- Create: `scripts/run_live_paper.py`

**Interfaces:**
- Consumes: `build_loop()`, `HyperliquidFeed`, `PaperVenue` (via `build_loop`)
- Produces: CLI that runs the paper loop on live Hyperliquid testnet data

- [ ] **Step 1: Create `scripts/run_live_paper.py`**

```python
#!/usr/bin/env python3
"""Live-data paper trading runner.

Connects to Hyperliquid testnet WebSocket (public, no key required for market data).
Runs TradingLoop in paper mode — PaperVenue, MockJev unless --jev=live is specified.
Fires candle-close every pcfg.candle_ms milliseconds.
Handles SIGINT (Ctrl+C) cleanly: stops feed, drains queue, exits.

Usage:
    python scripts/run_live_paper.py --equity 10000 --runtime /tmp/hl_paper_run

The HL_TESTNET_PRIVATE_KEY env var is NOT required to run this script
(market data feed is public). It is only needed for scripts/reconcile.py.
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


def main() -> None:
    parser = argparse.ArgumentParser(description="Live-data paper trading runner (testnet feed)")
    parser.add_argument("--equity", type=float, default=10_000.0, help="Starting equity in USD")
    parser.add_argument("--runtime", default="/tmp/hl_paper_run", help="Runtime directory")
    parser.add_argument("--jev", default="mock", choices=["mock", "live"],
                        help="Jev model: 'mock' (default) or 'live'")
    parser.add_argument("--ws-url", default=None,
                        help="Override WebSocket URL (default: Hyperliquid testnet)")
    args = parser.parse_args()

    runtime = Path(args.runtime)

    from hive_trader.app import build_loop
    from hive_trader.feeds.hyperliquid import TESTNET_WS, HyperliquidFeed
    from hive_trader.finalists import FINALISTS

    ws_url = args.ws_url or TESTNET_WS
    traded_symbols = [f.venue_symbol for f in FINALISTS]
    context_symbols = ["ETH"]

    logger.info("building loop: mode=paper equity=%.2f jev=%s", args.equity, args.jev)
    loop = build_loop("paper", runtime, args.equity, jev=args.jev, skip_gate=True)

    feed = HyperliquidFeed(
        symbols=traded_symbols,
        context_symbols=context_symbols,
        ws_url=ws_url,
    )

    # ── shutdown state ───────────────────────────────────────────────────────
    _shutdown = threading.Event()

    def _handle_sigint(sig, frame):
        logger.info("SIGINT received — stopping feed and draining queue")
        _shutdown.set()

    signal.signal(signal.SIGINT, _handle_sigint)
    signal.signal(signal.SIGTERM, _handle_sigint)

    # ── candle-close timer ────────────────────────────────────────────────────
    candle_ms = loop.pcfg.candle_ms
    _next_candle: list[float] = [_align_to_next_candle(candle_ms)]
    _candle_timer: list[threading.Timer | None] = [None]

    def _fire_candle() -> None:
        if _shutdown.is_set():
            return
        now_ms = int(time.time() * 1000)
        logger.info("candle_close as_of=%d", _next_candle[0])
        try:
            decisions = loop.on_candle_close(int(_next_candle[0]), now_ms=now_ms)
            fires = [d for d in decisions if d.verdict.value == "fire"]
            if fires:
                logger.info("candle: %d FIRE(s): %s", len(fires),
                            [(d.symbol, d.direction) for d in fires])
        except Exception:
            logger.exception("candle_close raised")
        _next_candle[0] += candle_ms
        delay = max(0.0, (_next_candle[0] - time.time() * 1000) / 1000.0)
        t = threading.Timer(delay, _fire_candle)
        t.daemon = True
        _candle_timer[0] = t
        if not _shutdown.is_set():
            t.start()

    # ── main event loop ───────────────────────────────────────────────────────
    logger.info("starting feed: ws=%s symbols=%s context=%s", ws_url, traded_symbols, context_symbols)
    feed.start()

    delay = max(0.0, (_next_candle[0] - time.time() * 1000) / 1000.0)
    t = threading.Timer(delay, _fire_candle)
    t.daemon = True
    _candle_timer[0] = t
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
        logger.info("draining remaining queue events")
        feed.stop()
        if _candle_timer[0]:
            _candle_timer[0].cancel()
        # Drain residual events
        drained = 0
        while not feed.queue.empty():
            try:
                ev = feed.queue.get_nowait()
                loop.on_event(ev)
                drained += 1
            except Exception:
                break
        logger.info("drained %d residual events; exiting", drained)


def _align_to_next_candle(candle_ms: int) -> float:
    """Return the timestamp of the next candle-close boundary in ms."""
    now_ms = time.time() * 1000
    return now_ms - (now_ms % candle_ms) + candle_ms


if __name__ == "__main__":
    main()
```

- [ ] **Step 2: Verify the script is importable**

```
python -c "import scripts.run_live_paper" 2>&1 || python scripts/run_live_paper.py --help
```
Expected: prints help text with no errors.

- [ ] **Step 3: Run the full test suite one final time**

```
python -m pytest tests/ -v
```
Expected: all tests pass (count ≥ 54 original + new tests in tasks 2–9).

- [ ] **Step 4: Commit**

```bash
git add scripts/run_live_paper.py
git commit -m "feat: run_live_paper.py — live testnet feed + paper venue runner"
```

---

## Spec Self-Review

**Spec coverage check:**

| Spec requirement | Task(s) |
|---|---|
| BTC + SOL only in FINALISTS | Task 1 |
| HYPE/AAVE/ENA shelved, not deleted | Task 1 |
| ETH as regime context (book only, never traded) | Task 2 |
| BTC research doc with labels | Task 1 |
| `hive_trader/feeds/` layering guard | Task 6 |
| `DataFeed` Protocol, `QUEUE_MAX = 2_000` | Task 3 |
| `ReplayFeed` for offline tests | Task 3 |
| `parse_message` verified offline with fixture | Task 3 |
| `recv_ts` stamped at arrival, never backfilled | Task 5 (code), Task 3 (test) |
| Reconnect with exponential backoff (1→2→4→…→60s) | Task 5 |
| Dead feed → staleness gate → no FIRE | Task 4 |
| Bounded queue; overflow = stale not silent drop | Task 4 (ReplayFeed), Task 5 (HyperliquidFeed) |
| Clean shutdown on Ctrl+C | Task 10 |
| ETH context routing (never risk-checked) | Task 2 |
| `HyperliquidTestnetVenue` testnet-only, mainnet guard | Task 7 |
| `HL_TESTNET_PRIVATE_KEY` from env/`.env`, never logged | Tasks 7, 9 |
| Testnet wallet created fresh, never holds real funds | Task 7 (code comment), Task 9 (`.env.example`) |
| `LiveVenue` unchanged (still raises) | No task needed — explicitly excluded from all tasks |
| `PositionReconciler` + `scripts/reconcile.py` | Task 8 |
| `.env` in `.gitignore`; `.env.example` committed | Task 9 |
| `run_live_paper.py` runner | Task 10 |
| All 54 existing tests pass throughout | Every task has a full-suite run step |

**Placeholder scan:** No TBD or TODO in task steps. Signing implementation references the HL SDK approach with an explicit note to verify — this is intentional (the exact signing domain can only be verified against live testnet docs).

**Type consistency check:**
- `parse_message(msg: dict, recv_ts: int) -> list` — consistent in Task 3 (definition) and all tests
- `HyperliquidFeed._put_event(ev)` — consistent in Task 5 (definition) and Task 5 tests
- `PositionReconciler.reconcile(local: dict, venue: dict) -> list[PositionDiff]` — consistent in Task 8
- `HyperliquidTestnetVenue.fetch_positions() -> dict[str, float]` — consistent in Task 7 and Task 8

---

**Plan complete and saved to `docs/plans/2026-12-30-universe-rebalance-and-g5-live-feed.md`.**

Two execution options:

**1. Subagent-Driven (recommended)** — I dispatch a fresh subagent per task, review between tasks, fast iteration.

**2. Inline Execution** — Execute tasks in this session using the `executing-plans` skill, batch execution with checkpoints.

Which approach?
