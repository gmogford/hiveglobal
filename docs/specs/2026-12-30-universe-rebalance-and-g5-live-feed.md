# Spec: Universe Rebalance + G5 Live Data & Exchange Adapter

**Date:** 2026-12-30  
**Author:** gmogford  
**Status:** awaiting approval  
**Gate:** G5 (docs/00_AGENKIT_PHASES.md)  
**Constraint:** paper-only execution throughout; no mainnet orders, no live keys.

---

## 0. Two deliverables, one spec

This spec covers two sequential steps that must be reviewed and committed separately:

| Step | Deliverable | Gate impact |
|------|-------------|-------------|
| **1. Universe rebalance** | BTC added, HYPE/AAVE/ENA shelved, ETH as context | Bundle hash changes → G4 re-approval required |
| **2. G5 live data + exchange adapter** | Hyperliquid WebSocket feed + testnet venue + reconciler | G5 gate: testnet round-trip + 0 reconciliation diffs over 24h |

Each step is built, tested, and committed before the next begins.

---

## 1. Universe rebalance

### 1.1 New FINALISTS tuple

| Symbol | Venue symbol (HL) | Directions | Role | Change |
|--------|-------------------|------------|------|--------|
| BTC | `BTC` | long, short | Liquidity anchor | **New** |
| SOL | `SOL` | long, short | High-beta L1 | Unchanged |

HYPE, AAVE, and ENA are removed from `FINALISTS`. They are **shelved, not deleted** — their research docs remain in `docs/research/` with a "SHELVED" header noting the reason (universe narrowed to on-venue assets for G5 simplicity; re-evaluate at G6).

### 1.2 ETH as regime context (not traded)

ETH is tracked but never traded. It has no `Finalist` entry and never enters `self.finalists`, `self.engines`, or the Jev question set.

The feed subscribes to ETH's L2 book. `TradingLoop` holds a separate `self.context_engines: dict[str, StateEngine]` for ETH. At each candle close, the ETH engine's current mid is injected into every traded snapshot as a new field `eth_mid` (rounded to 2 dp, `None` if no book yet). This gives Jev passive BTC-alt correlation context without adding an ETH position.

**ETH events are never risk-checked, never trigger decisions, and are never routed to `self.engines`.**

### 1.3 BTC research document

A new `docs/research/BTC.md` is added covering:
- Price and market cap (with source date and label)
- ETF status [CONFIRMED]
- Halving schedule [CONFIRMED]
- Value accrual thesis (liquidity anchor rationale)
- Bull / bear / invalidation structured the same way as existing research docs
- Note that BTC is added as the liquidity anchor; it is the most liquid name on Hyperliquid perps with the tightest spreads, making it the lowest-cost candidate for testing that the feed and venue adapter work before smaller names are added back

### 1.4 Per-symbol caps

BTC: no `max_position_frac` override — the global cap in `limits.json` applies.  
SOL: existing entry unchanged.  
The `per_symbol_cap` dict in `build_loop()` changes accordingly.

### 1.5 Bundle hash and approval

Changing `FINALISTS` changes the bundle hash computed in `gate.bundle()`. The existing `approved.lock.json` becomes invalid. The operator must run `scripts/approve.py --mode paper` after Step 1 passes tests before Step 2 can be started.

### 1.6 Test updates

Any test that hardcodes HYPE, AAVE, or ENA symbol names must be updated to BTC or SOL. The layering test (`test_layering.py`) is symbol-agnostic and needs no change. The full suite must pass at 0 failures before committing Step 1.

---

## 2. G5 live data + exchange adapter

### 2.1 Scope boundary

| In scope | Out of scope |
|----------|--------------|
| Hyperliquid WebSocket feed (public, no auth) | Any mainnet order submission |
| Hyperliquid testnet venue adapter | Changes to risk layer, kill switch, hard limits |
| ETH regime context routing | Changes to approval lock logic |
| Position reconciler (testnet vs local book) | `LiveVenue` unblocking (stays blocked until G6) |
| Candle-close timer for the live runner | `run_paper.py` logic (unchanged) |
| Bounded queue with stale-on-overflow | Any ML/calibration changes |
| Dead-feed staleness test | Funding adapter beyond what HL's WS already pushes |

### 2.2 New modules

```
hive_trader/
  feeds/
    __init__.py          # exports HyperliquidFeed, ReplayFeed
    base.py              # DataFeed Protocol + QUEUE_MAX constant
    hyperliquid.py       # HyperliquidFeed: live async WS → queue
    replay.py            # ReplayFeed: plays back fixtures (offline tests)
  execution/
    base.py              # unchanged (Venue Protocol, LiveVenue blocked)
    paper.py             # unchanged
    hyperliquid.py       # HyperliquidTestnetVenue (new, testnet only)
    reconcile.py         # PositionReconciler (new)
scripts/
  run_live_paper.py      # live feed + paper venue runner (replaces run_paper.py's mock feed)
  reconcile.py           # G5 gate check: compare testnet positions vs risk_state.json
docs/
  research/
    BTC.md               # new (Step 1)
```

No existing module is deleted or structurally changed in Step 2. The layering constraint is extended: `hive_trader/feeds/` must not import from `risk`, `policy`, `execution`, or `loop`.

### 2.3 DataFeed Protocol

```python
# hive_trader/feeds/base.py
class DataFeed(Protocol):
    def start(self) -> None: ...      # starts background thread; idempotent
    def stop(self) -> None: ...       # signals shutdown; blocks until thread exits
    @property
    def queue(self) -> queue.Queue:   # the bounded event queue
        ...

QUEUE_MAX = 2_000  # max events buffered; overflow = stale, not silent drop
STALE_SYMBOL_ON_OVERFLOW = True
```

### 2.4 HyperliquidFeed

**Thread model:** A single daemon thread runs an `asyncio` event loop. The WebSocket client lives inside that loop. All other code — including `TradingLoop` — runs in the main thread and reads from `queue.Queue` synchronously.

**Causality rule:** `recv_ts = int(time.time() * 1000)` is stamped at the moment the raw message bytes arrive. It is never backfilled, inferred from exchange timestamps, or invented during a disconnect.

**Subscriptions (Hyperliquid public WebSocket, no auth required):**

| Channel | Coins | Produces |
|---------|-------|----------|
| `l2Book` | BTC, SOL, ETH | `BookUpdate` (top-5 levels each side) |
| `trades` | BTC, SOL | `TradePrint` |
| `activeAssetCtx` / funding channel | BTC, SOL | `FundingUpdate` (rate_8h) |

Exact subscription message shapes are verified against the current Hyperliquid API documentation before implementation. The adapter is defensive: unexpected fields are ignored; missing required fields log a warning and drop the message.

**Queue overflow:** `queue.put_nowait()` is used. On `queue.Full`:
- Log `WARNING: queue full for {symbol}, treating as stale`
- Record the symbol in an internal `stale_symbols` set
- The main runner checks `feed.is_stale(symbol)` before accepting events for that symbol; a stale symbol produces no snapshots (equivalent to `snapshot()` returning `None`)
- The stale flag clears automatically on the next successfully queued event for that symbol

**Reconnect with backoff:**
- Initial backoff: 1 s
- Doubles on each failure: 1 → 2 → 4 → 8 → … → 60 s (cap)
- Resets to 1 s on a stable connection (defined as: connected and messages received for ≥ 30 s)
- During any disconnect, no synthetic events are produced. The engines receive no updates. `age_ms` grows in every subsequent snapshot.

**Dead-feed → no entries (staleness gate):**  
`StateEngine.snapshot()` already includes `age_ms = as_of - last_book.recv_ts`. `policy.py` already has a maximum-age gate. The spec requires a test that proves this chain works end-to-end: a feed that stops producing events must result in zero `FIRE` verdicts after the configured staleness threshold. If the existing policy gate does not check `age_ms`, it must be added as part of this step (not as a separate policy change — it is a prerequisite for the G5 test to be meaningful).

**Shutdown:** The feed exposes a `stop()` method that sets a `threading.Event`. The asyncio loop checks the event and closes the WebSocket cleanly. `TradingLoop` runner calls `feed.stop()` on `SIGINT` or `SIGTERM`, drains remaining queued events, then exits. No events are discarded on shutdown.

**ETH context routing in TradingLoop:**  
`on_event()` checks whether `ev.symbol` is in `self.context_engines`. ETH events go to `context_engines["ETH"]`; they never touch `self.engines`, `self.books`, or `self.risk`. ETH never receives a `pre_trade_check`. The ETH mid is read from `context_engines["ETH"]` inside `on_candle_close()` and injected into each traded symbol's snapshot fields as `eth_mid`.

### 2.5 ReplayFeed

`ReplayFeed` takes a list of `(recv_ts, raw_message_str)` tuples (or loads them from a JSON fixture file). It immediately puts events onto the queue in order and then stops. Used exclusively in tests; production code never references it.

Fixture files live in `tests/fixtures/hl_feed_sample.json`. The file contains a representative 5-minute window of real HL messages (book updates, trades, one funding update) for BTC and SOL, recorded manually from the testnet WS. It is committed to the repo and versioned.

### 2.6 Candle-close timer

`scripts/run_live_paper.py` owns the candle-close timer:

```
threading.Timer(seconds_to_next_close, _fire_candle_close).start()
```

- Candle period comes from `pcfg.candle_ms`
- Timer is reset after each fire
- On `SIGINT`: cancel the pending timer, call `feed.stop()`, drain the queue, exit

The timer is not tested directly (it is a runner concern). The loop's `on_candle_close()` is tested with explicit `as_of` arguments, unchanged from existing tests.

### 2.7 HyperliquidTestnetVenue

Implements the `Venue` Protocol. Targets Hyperliquid testnet **only**.

```python
class HyperliquidTestnetVenue:
    TESTNET_BASE = "https://api.hyperliquid-testnet.xyz"
    name = "hl_testnet"

    def __init__(self, private_key: str) -> None:
        # Raises ValueError if private_key is None or empty.
        # Never accepts a mainnet URL; it is hardcoded.
        ...

    def submit(self, order: Order, book: BookUpdate) -> list[Fill]:
        # Places a marketable-limit IOC order on testnet via REST.
        # Returns fills parsed from the exchange response.
        # Raises HyperliquidTestnetError on network failure (caller handles retry/veto).
        ...
```

**Authentication:** Hyperliquid uses EIP-712 message signing. The private key is read from the environment variable `HL_TESTNET_PRIVATE_KEY`, or from a `.env` file in the repo root (loaded via `python-dotenv`; `.env` is in `.gitignore`). The key **must belong to a brand-new wallet created exclusively for testnet use that never holds real funds**. It is never logged, printed, included in tracebacks, or stored in any committed file. The key grants only trading permissions on a testnet account; withdrawal permissions are never requested.

**Mainnet guard:** The class has no parameter for the base URL. `TESTNET_BASE` is a class-level constant. Any attempt to monkey-patch it at runtime raises `PermissionError` (enforced via `__setattr__`). This is belt-and-braces: the real guard is that no mainnet key ever exists in the environment.

**NOT wired into `build_loop()`.** The main trading path uses `PaperVenue` throughout G5. `HyperliquidTestnetVenue` is only instantiated in `scripts/reconcile.py` and in the testnet round-trip test.

### 2.8 PositionReconciler

```python
@dataclass
class PositionDiff:
    symbol: str
    local_qty: float    # from risk_state.json
    venue_qty: float    # from testnet account
    abs_diff: float

class PositionReconciler:
    def fetch_venue_positions(self, venue: HyperliquidTestnetVenue) -> dict[str, float]:
        """REST call to testnet. Returns {symbol: signed_qty}."""

    def load_local_positions(self, risk_state_path: Path) -> dict[str, float]:
        """Reads risk_state.json. Raises if file missing or unreadable (fail closed)."""

    def reconcile(self, local: dict, venue: dict) -> list[PositionDiff]:
        """Returns one PositionDiff per symbol where abs(local - venue) > TOLERANCE."""

TOLERANCE = 0.0001  # fractional qty; rounding noise below this is not a diff
```

`scripts/reconcile.py` calls this, prints diffs, and exits non-zero if any diff exceeds `TOLERANCE`. The G5 gate requires this script to exit 0 over a 24h testnet run.

### 2.9 Test coverage

| Test file | What it covers |
|-----------|----------------|
| `tests/test_feed.py` | ReplayFeed produces correct BookUpdate/TradePrint/FundingUpdate; recv_ts is stamped at ingest time; queue overflow logs warning and marks symbol stale; a stale symbol produces no FIRE verdicts after staleness threshold (dead-feed test) |
| `tests/test_hyperliquid_venue.py` | Instantiation with valid private key: OK; with empty key: ValueError; `submit()` with mocked HTTP: returns correctly parsed fills; mainnet URL cannot be injected |
| `tests/test_reconcile.py` | Matching positions: empty diff list; mismatched positions: correct PositionDiff; missing risk_state.json: raises (fail closed) |
| `tests/test_layering.py` | Extended: `hive_trader/feeds/` must not import from `risk`, `policy`, `execution`, `loop` |
| Existing 54 tests | Must continue to pass 0 failures (Step 2 adds no changes to existing modules) |

All tests run offline. No real network calls in the test suite. HTTP and WebSocket are mocked/replayed.

### 2.10 What stays unchanged

- `hive_trader/execution/base.py` — `LiveVenue` still raises `LiveVenueNotApproved`
- `hive_trader/risk.py` — no changes
- `hive_trader/policy.py` — only the `age_ms` gate if currently absent (a fix, not a feature)
- `hive_trader/review/gate.py` — approval lock logic unchanged
- `scripts/approve.py` — unchanged
- `run_paper.py` — unchanged; continues to work for paper-only runs with `MockJev`

---

## 3. G5 gate checklist

The gate passes when:

- [ ] `python -m pytest` exits 0 (all tests including new ones)
- [ ] Dead-feed test passes: no FIRE after staleness threshold with a silent feed
- [ ] `scripts/run_live_paper.py` connects to HL testnet WS and streams events for ≥60 s without error
- [ ] `HyperliquidTestnetVenue.submit()` round-trips a testnet order and returns a fill
- [ ] `scripts/reconcile.py` runs against the testnet account and exits 0
- [ ] `scripts/reconcile.py` exits 0 continuously over a 24h testnet window (operator verification)
- [ ] No mainnet URLs anywhere in `hive_trader/feeds/` or `hive_trader/execution/hyperliquid.py`
- [ ] `HL_TESTNET_PRIVATE_KEY` is not committed in any file

---

## 4. Out of scope (explicitly)

- Venue-native stop orders: noted as a G5 requirement in `docs/FINAL_CHECK.md` point 4. This spec acknowledges the gap. Native stops will be part of the G6 live-approval checklist; they are not built here because the execution path remains `PaperVenue` throughout.
- Mainnet trading of any kind.
- Changes to Jev schema, calibration, or policy thresholds.
- Multi-venue support.
- Any UI or dashboard.
