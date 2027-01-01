# Read-Only Monitoring Dashboard — Design Spec

**Goal:** A localhost-only Streamlit app that shows live trading status, risk metrics, price charts, decisions, positions, calibration, and escalations — with a single write control: trip the kill switch.

**Architecture:** Standalone `dashboard/` package alongside `hive_trader/`. Reads flat runtime files only. The trading loop is not aware of the dashboard.

**Tech stack:** Python 3.11+, Streamlit ≥ 1.35, Plotly ≥ 5.20, Pandas ≥ 2.0, streamlit-autorefresh ≥ 1.0.

---

## Global Constraints

- `dashboard/` must never import from `hive_trader.execution` — enforced by the layering test.
- No write operations except: atomically overwriting `killswitch.json` on operator confirmation.
- Bind to `localhost` only — set via `.streamlit/config.toml`.
- Auto-refresh every 10 seconds via `st_autorefresh(interval=10_000)`.
- All data is read on every refresh; no caching state across refreshes.
- Runtime path passed as `--runtime <path>` CLI arg; default `runtime/live_paper`.
- `uv run --extra dashboard streamlit run dashboard/app.py -- --runtime runtime/live_paper`.

---

## Runtime File Formats (read-only sources)

### `runtime/<run>/ledger.jsonl`

Append-only JSONL. Each line is a JSON object with a `kind` field and `ts` (epoch ms). Relevant kinds:

| kind | Key fields |
|---|---|
| `risk_state_restored` | `equity`, `hwm`, `drawdown`, `day_halted`, `requested_equity`, `positions` (symbol → qty), `ts` |
| `mark` | `symbol`, `mid`, `ts` |
| `jev_call` | `meta.latency_ms`, `n_answers`, `wall_ms`, `ts` |
| `decision` | `decision.symbol`, `decision.verdict`, `decision.p_calibrated`, `decision.reasons`, `decision.stop_px`, `decision.take_px`, `answer.direction_probs`, `snapshot`, `ts` |
| `order` | `order.client_id`, `order.symbol`, `order.side`, `order.qty`, `order.reason`, `ts` |
| `fill` | `fill.client_id`, `fill.symbol`, `fill.side`, `fill.qty`, `fill.px`, `fill.fee`, `equity`, `ts` |
| `miss` | `order.symbol`, `reason`, `ts` |
| `risk_veto` | `order.symbol`, `reasons`, `ts` |

- `risk_state_restored` is written on every restart that finds a saved book, so there can be zero, one or many. It has no `cash` field.
- A fill has no reason of its own. Join to `order` on `client_id`; `order.reason` is `entry`, `stop`, `take` or `max_drawdown`.
- Kill-switch trips and escalations have no ledger kind. Read them from `killswitch.json` and `escalations/open/`.
- The loop may be appending during a read, so an incomplete final line is expected.

### `runtime/<run>/risk_state.json`

```json
{
  "cash": 10000.0,
  "hwm": 10000.0,
  "day": 20818,
  "day_halted": false,
  "day_start_equity": 10000.0,
  "fees_paid": 0.0,
  "marks": {"BTC": 49649.5, "SOL": 186.3},
  "positions": {
    "BTC": {"qty": 0.002, "avg_px": 49200.0, "stop_px": 48000.0, "take_px": 52000.0}
  },
  "start_equity": 10000.0,
  "saved_at": 1798757115401,
  "version": 1
}
```

Equity = `cash + sum(pos.qty * marks.get(sym, pos.avg_px) for sym, pos in positions.items())`.

- The file is saved on state changes (fill, new high-water mark, day roll, halt, accepted entry), not on every mark. `marks` and `saved_at` can therefore be old.
- `qty` is signed: negative means short.
- Closed positions stay in `positions` with `qty: 0.0`.

### `runtime/<run>/killswitch.json`

```json
{"armed": true, "tripped": false, "reason": ""}
```

If file is missing or unreadable, or `tripped` is absent: treat as tripped (fail-closed).

**What a trip does:** `KillSwitch.state()` re-reads this file on every `pre_trade_check`, so a dashboard trip takes effect at the next order attempt, with no restart. It blocks new entries only. It does **not** flatten open positions; stops, takes and the drawdown flatten keep working.

**Known limit:** a trip raised by the loop itself (max drawdown) is also held in memory. Re-arming the file does not clear it until the runner restarts, so the file can read "ok" while the loop is still blocking entries.

### `runtime/<run>/status.json` (written by heartbeat)

```json
{
  "ts_ms": 1798757115401,
  "mode": "paper",
  "symbols": {
    "BTC": {"mid": 49662.5, "last_book_ts_ms": 1798757115000, "books_60s": 142},
    "SOL": {"mid": 186.3,   "last_book_ts_ms": 1798757114000, "books_60s": 89},
    "ETH": {"mid": 2500.1,  "last_book_ts_ms": 1798757114500, "books_60s": 23}
  }
}
```

`mid` and `last_book_ts_ms` are `null` for a symbol with no book yet. `mode` is always `"paper"` for this runner.

Runner is considered **stopped** if `ts_ms` is more than 90 s before the current wall-clock time (allows one 60 s heartbeat interval plus 30 s of delay). The first heartbeat comes 60 s after startup, so a restarted runner can show as stopped for up to a minute.

### `runtime/<run>/escalations/open/<ticket_id>.json`

```json
{"id": "BTC-1798757400000", "symbol": "BTC", "ts": 1798757400000, "reasons": ["..."], "context": {}}
```

### `runtime/reviews/<YYYY-MM-DD>/proposal.json`

Written by `hive_trader.review.nightly`. This folder is a **sibling** of the run folder, so the dashboard reads `runtime.parent / "reviews"`. Metrics are nested under `evidence`:

```json
{
  "status": "PENDING_REVIEW",
  "date": "2027-01-01",
  "changes": [],
  "evidence": {
    "n_scored": 187,
    "n_independent": 16,
    "brier_skill_raw": 0.041,
    "brier_skill_independent": 0.038,
    "reliability_raw": [
      {"bin": "0.4-0.5", "n": 42, "mean_p": 0.46, "freq": 0.52}
    ]
  }
}
```

Use `brier_skill_independent`, the non-overlapping figure the review designates as gate evidence. It can be `null` or `NaN`.

`scripts/nightly_review.py` reads `runtime/paper/ledger.jsonl` by default. To review this run, use:

```bash
uv run python scripts/nightly_review.py --ledger runtime/live_paper/ledger.jsonl
```

The proposal does not record which ledger it scored, and every run shares the folder. The panel must say so.

If no review files exist: display a "No nightly review yet" placeholder.

---

## Heartbeat Extension (`scripts/run_live_paper.py`)

`_heartbeat(...)` gains an optional `status_path: Path | None = None` parameter. When provided, after logging it atomically writes `status.json`. A failed write must not stop the trading loop: `_heartbeat` is called outside the loop's exception handling, so it catches `OSError` and logs a warning.

```python
try:
    tmp = status_path.parent / ".status.tmp"
    tmp.write_text(json.dumps(payload))
    os.replace(tmp, status_path)  # POSIX-atomic
except OSError:
    logger.warning("status write failed", exc_info=True)
```

`main()` computes `status_path = runtime / "status.json"` and passes it to `_heartbeat`. The test for `_heartbeat` (`test_heartbeat_logs_mid_prices_and_warns_on_zero_books`) is extended to verify that when `status_path` is given the file is written with the correct shape, including `null` values for a symbol with no book. A second test checks that an unwritable path logs a warning and does not raise.

---

## File Structure

```
dashboard/
  __init__.py          empty
  readers.py           pure functions — read runtime files, return plain dicts/dataclasses
  panels.py            Streamlit rendering — one function per panel, calls readers
  killswitch.py        the only write — atomic trip, no Streamlit import
  app.py               entry point — layout, auto-refresh, CLI args, kill-switch control

.streamlit/
  config.toml          [server] address = "localhost"

tests/
  test_dashboard_readers.py   tests for readers.py (no Streamlit)
  test_dashboard_killswitch.py  trip, checked against the real risk layer
  fixtures/
    sample_ledger.jsonl       25–30 representative records
    sample_risk_state.json
    sample_killswitch.json
    sample_status.json
    sample_proposal.json
```

---

## `dashboard/readers.py`

File readers accept a `runtime: Path` argument; derived functions accept ledger records. All return plain Python dicts or lists — no Streamlit, no Plotly, no Pandas.

```python
def read_ledger(runtime: Path) -> list[dict]
    # Returns all records from ledger.jsonl, [] if missing.
    # Skips an unparsable final line (write in progress). A bad line elsewhere raises.

def read_risk_state(runtime: Path) -> dict | None
    # Returns parsed risk_state.json, None if missing or unreadable.

def read_killswitch(runtime: Path) -> dict
    # Returns {"armed": bool, "tripped": bool, "reason": str}.
    # On any read/parse error: returns {"armed": False, "tripped": True, "reason": "unreadable"}.

def read_status(runtime: Path) -> dict | None
    # Returns parsed status.json, None if missing.

def read_open_escalations(runtime: Path) -> list[dict]
    # Returns list of open ticket dicts from escalations/open/*.json.

def read_latest_review(runtime: Path) -> dict | None
    # Returns latest <runtime.parent>/reviews/<date>/proposal.json by date sort, None if none exist.

def equity_curve(records: list[dict], start_equity: float) -> tuple[list[tuple[int, float]], float]
    # Returns ([(ts_ms, equity)], final_cash) — one point per candle close.
    # start_equity comes from risk_state.json.
    # Algorithm:
    #   1. Start with cash = start_equity and no positions.
    #   2. Walk records in file order. Ignore risk_state_restored: a restart resumes
    #      the same book, so the replay carries straight on.
    #   3. On fill: signed = qty if side == "buy" else -qty
    #               cash -= signed * px + fee;  pos[sym] += signed
    #      Use the fill price as the mark if the symbol has none yet.
    #   4. On mark: update that symbol's mark. Emit one point per distinct ts, after all
    #      marks sharing that ts: equity = cash + sum(pos[sym] * mark[sym]).
    # Returns ([], start_equity) if there are no mark records.

def current_equity(risk_state: dict, status: dict | None) -> tuple[int, float]
    # (ts_ms, equity) from saved cash and positions, valued at status mids.
    # Falls back to risk_state marks and saved_at if status is missing or lacks a held symbol.

def rejection_reason_counts(records: list[dict]) -> dict[str, int]
    # From decision records with verdict=="reject": count by reason.split(" ")[0], the same
    # rule the nightly review uses. Full strings embed values ("p_cal 0.730 <= 0.8"), so
    # counting them whole would give almost every rejection its own bar.
    # Returns {"reason_key": count, ...} sorted by count descending.

def fill_markers(records: list[dict]) -> list[dict]
    # From fill records joined to order records on client_id:
    # [{"symbol", "side", "price", "ts", "reason"}, ...]
```

---

## `dashboard/killswitch.py`

```python
def trip(runtime: Path, reason: str = "operator-dashboard") -> None
    # Atomic write (temp file + os.replace) to killswitch.json:
    # {"armed": True, "tripped": True, "reason": reason, "ts": <now_ms>}
    # Lets OSError propagate so the UI can report the failure.
```

---

## `dashboard/panels.py`

One function per panel. Each function is self-contained — it calls readers, builds its chart or table, and renders it. Panels do not call each other.

```python
def panel_status_bar(runtime: Path) -> None
def panel_equity_curve(runtime: Path, limits: dict) -> None
def panel_price_chart(runtime: Path, symbol: str) -> None
def panel_decisions(runtime: Path) -> None           # table + rejection bar chart side-by-side
def panel_positions(runtime: Path) -> None
def panel_brier(runtime: Path) -> None
def panel_escalations(runtime: Path) -> None
```

`limits: dict` is `config/limits.json` parsed once in `app.py` and passed down.

---

## `dashboard/app.py`

```python
# Entry point. Streamlit page config, argument parsing, layout, auto-refresh.

import argparse, json, sys
from pathlib import Path
import streamlit as st
from streamlit_autorefresh import st_autorefresh

# Streamlit puts dashboard/ on sys.path, not the repo root, and the project is not installed.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from dashboard import killswitch, panels, readers

def _parse_args() -> Path:
    # Streamlit passes everything after "--" as the app's argv at sys.argv[1:].
    # argparse with --runtime (str, default "runtime/live_paper") → return Path(args.runtime).
    ...

def main() -> None:
    st.set_page_config(page_title="hive-trader", layout="wide")
    st_autorefresh(interval=10_000, key="refresh")
    runtime = _parse_args()
    limits = json.loads((ROOT / "config/limits.json").read_text())

    panels.panel_status_bar(runtime)
    st.divider()

    col1, col2 = st.columns(2)
    with col1:
        panels.panel_equity_curve(runtime, limits)
    with col2:
        panels.panel_positions(runtime)

    col3, col4 = st.columns(2)
    with col3:
        panels.panel_price_chart(runtime, "BTC")
    with col4:
        panels.panel_price_chart(runtime, "SOL")

    panels.panel_decisions(runtime)

    col5, col6 = st.columns(2)
    with col5:
        panels.panel_brier(runtime)
    with col6:
        panels.panel_escalations(runtime)

    # Sidebar: kill-switch control
    with st.sidebar:
        _sidebar_killswitch(runtime)

def _sidebar_killswitch(runtime: Path) -> None:
    ks = readers.read_killswitch(runtime)
    if ks["tripped"]:
        st.sidebar.error("Kill switch: TRIPPED")
        return
    if st.sidebar.button("Trip kill switch", type="primary"):
        st.session_state["ks_confirming"] = True
    if st.session_state.get("ks_confirming"):
        st.sidebar.warning("Blocks new entries. Does not close open positions.")
        text = st.sidebar.text_input("Type CONFIRM to proceed")
        if st.sidebar.button("Confirm trip", type="primary") and text == "CONFIRM":
            try:
                killswitch.trip(runtime)
            except OSError as e:
                st.sidebar.error(f"TRIP FAILED, kill switch not changed: {e}")
                return
            st.session_state["ks_confirming"] = False
            st.rerun()
```

---

## Panels — rendering detail

### Status bar
Five `st.metric` or `st.badge` widgets in `st.columns(5)`:
- **Mode** — `status["mode"]` or "unknown"
- **Runner** — green "running" / red "stopped" based on `status["ts_ms"]` age vs 90 s threshold
- **Heartbeat** — `"{n}s ago"` from `status["ts_ms"]`
- **Feed** — `"BTC {age}ms | SOL {age}ms | ETH {age}ms"`, where age = `status["ts_ms"] - last_book_ts_ms` (feed age at the last heartbeat, not now). `null` shows "no book"
- **Kill switch** — `"armed / ok"` (green) / `"TRIPPED"` (red) / `"not armed"` (orange)

### Equity curve
Plotly `go.Figure` with:
- A line trace: the points from `equity_curve(records, risk_state["start_equity"])`
- Dashed line, "Daily loss halt (today)": `day_start_equity * (1 - limits["risk"]["max_daily_loss"])`
- Dashed line, "Max drawdown trip": `hwm * (1 - limits["risk"]["max_drawdown"])`
- Current equity dot from `current_equity(risk_state, status)`
- A warning below the chart if the replay's `final_cash` differs from `risk_state["cash"]` by more than 0.01: "Ledger and saved book disagree; the curve may be wrong." This happens if the risk state was deleted to start a fresh book while the old ledger was kept.
- If `risk_state` is missing: `st.info("No saved book yet")`

Both limits come from `risk_state.json` and match `RiskManager`, which measures daily loss from the day's opening equity (UTC) and drawdown from the high-water mark. The lines show today's thresholds, not historical ones.

- X axis: datetime (convert ts_ms with `pd.to_datetime(ts, unit="ms")`)

### Price charts
ETH has no chart on purpose: it is a context-only symbol, never traded, and writes no `mark` records.

Plotly `go.Figure` per symbol with:
- Line trace: `mark` records filtered to `symbol` — `(ts, mid)`
- Scatter trace (triangles up, green) for buy fills with reason `entry`
- Scatter trace (triangles down, red) for sell fills with reason `entry` (these open shorts)
- Scatter trace (small circles, pale) for stop/take exits (`reason in ("stop", "take", "max_drawdown")`)

### Decisions table + rejection bar chart
`st.columns(2)`:
- Left: `st.dataframe` of last 50 `decision` records, columns: `ts`, `symbol`, `verdict`, `p_calibrated`, `reasons` (joined with "; ")
- Right: Plotly horizontal bar chart of `rejection_reason_counts(records)` — reason on Y, count on X

### Positions
`st.dataframe` built from `risk_state["positions"]` where `qty != 0`:
- Columns: symbol, qty, avg_px, current_mid (from `status`), unrealised_pnl (qty × (mid - avg_px)), stop_px, take_px
- `st.info("No open positions")` if none remain after the filter

### Brier + calibration
`read_latest_review(runtime)` → if None: `st.info("No nightly review yet")`.
Otherwise:
- `ev = review["evidence"]`
- `st.metric("Brier skill (independent)", ...)` from `ev["brier_skill_independent"]`, 4 decimals, "n/a" if `None` or `NaN`
- `st.metric("Independent outcomes", ev["n_independent"])` + `st.metric("Outcomes scored", ev["n_scored"])`
- Caption: review date, and "Reviews are shared across runs; check this one scored the live_paper ledger"
- Plotly scatter titled "Raw calibration": X = `mean_p`, Y = `freq` per `ev["reliability_raw"]` bin, plus a dashed diagonal (perfect calibration line). Axis labels "Forecast probability" / "Observed frequency".

### Escalations
`read_open_escalations(runtime)` → `st.dataframe` with columns: ticket_id (`id`), symbol, ts (datetime), reasons (joined). Zero-row table renders as "No open escalations" via `st.info` before rendering. A cleared ticket stays in `open/` until the loop next tries to fire on that symbol, so the panel can list one that has already been cleared.

---

## Tests

### `tests/test_dashboard_readers.py`

All tests use the sample fixtures. No mocking of file I/O — just `tmp_path` copies of fixtures.

| Test | Assertion |
|---|---|
| `test_read_ledger_returns_all_records` | Count matches fixture line count |
| `test_read_ledger_skips_partial_final_line` | Truncated last line is ignored; earlier records are returned |
| `test_equity_curve_starts_at_start_equity` | First point == `start_equity`, with no `risk_state_restored` record present |
| `test_equity_curve_includes_fees` | Hand-computed equity and final cash after a buy and sell, fees included |
| `test_equity_curve_handles_short` | Opening a short and a falling mark raises equity |
| `test_equity_curve_survives_restart` | A mid-ledger `risk_state_restored` does not change the curve |
| `test_equity_curve_one_point_per_candle` | BTC and SOL marks at the same `ts` give one point |
| `test_current_equity_uses_status_mids` | Status mids take precedence over saved marks |
| `test_fill_markers_join_order_reason` | `stop` and `entry` reasons come from the matching `order` |
| `test_rejection_reason_counts` | `p_cal` reasons with different values are counted under one key |
| `test_read_risk_state_positions` | Known position in fixture is returned |
| `test_read_killswitch_missing_treated_as_tripped` | `read_killswitch` on missing file returns tripped |
| `test_read_latest_review_path_and_shape` | Finds the newest proposal in `runtime.parent / "reviews"`; `evidence` is present |
| `test_read_status_fresh` | `ts_ms` < 90s ago → not stale |
| `test_read_status_stale` | `ts_ms` > 90s ago → stale |
| `test_layering_dashboard_no_execution_imports` | No `hive_trader.execution` import in `dashboard/`, in either `import` or `from` form |

### `tests/test_dashboard_killswitch.py`

These use the real `KillSwitch` and `RiskManager`, so they fail if the file contract drifts.

| Test | Assertion |
|---|---|
| `test_trip_blocks_running_risk_layer` | A `RiskManager` created before the trip accepts an entry, then rejects one after it |
| `test_trip_still_allows_reduce_only_exit` | After the trip, a valid reduce-only order still passes |
| `test_trip_write_failure_raises` | An unwritable path raises `OSError` |

---

## pyproject.toml addition

```toml
[project.optional-dependencies]
dashboard = [
    "streamlit>=1.35",
    "plotly>=5.20",
    "pandas>=2.0",
    "streamlit-autorefresh>=1.0",
]
```

---

## What this spec does NOT include

- Live trading (no G6 venue).
- Order management, position sizing, limit changes.
- Kill-switch reset (manual operator action only).
- Authentication / TLS — localhost-only is the security boundary.
- Historical review browser beyond the latest nightly report.
