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
| `risk_state_restored` | `equity`, `hwm`, `drawdown`, `positions`, `ts` |
| `mark` | `symbol`, `mid`, `ts` |
| `jev_call` | `meta.latency_ms`, `n_answers`, `ts` |
| `decision` | `decision.symbol`, `decision.verdict`, `decision.p_calibrated`, `decision.reasons`, `decision.stop_px`, `decision.take_px`, `answer.direction_probs`, `snapshot`, `ts` |
| `fill` | `symbol`, `side`, `qty`, `price`, `reason`, `ts` |
| `risk_veto` | `order.symbol`, `reasons`, `ts` |
| `kill_switch_tripped` | `reason`, `ts` |
| `escalation` | `symbol`, `ticket_id`, `ts` |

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

Equity = `cash + sum(pos.qty * marks[sym] for sym, pos in positions.items())`.

### `runtime/<run>/killswitch.json`

```json
{"armed": true, "tripped": false, "reason": ""}
```

If file is missing or unreadable: treat as tripped (fail-closed).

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

Runner is considered **stopped** if `ts_ms` is more than 90 s before the current wall-clock time (tolerates one missed 60s heartbeat plus latency).

### `runtime/<run>/escalations/open/<ticket_id>.json`

```json
{"id": "BTC-1798757400000", "symbol": "BTC", "ts": 1798757400000, "reasons": ["..."], "context": {}}
```

### `runtime/reviews/<YYYY-MM-DD>/proposal.json`

Written by `hive_trader.review.nightly`. Key fields for the dashboard:

```json
{
  "status": "PENDING_REVIEW",
  "brier_skill": 0.038,
  "n_outcomes": 187,
  "reliability": [
    {"bin": "0.4-0.5", "n": 42, "mean_p": 0.46, "freq": 0.52},
    ...
  ]
}
```

If no review files exist: display a "No nightly review yet" placeholder.

---

## Heartbeat Extension (`scripts/run_live_paper.py`)

`_heartbeat(...)` gains an optional `status_path: Path | None = None` parameter. When provided, after logging it atomically writes `status.json`:

```python
tmp = status_path.parent / ".status.tmp"
tmp.write_text(json.dumps(payload))
os.replace(tmp, status_path)  # POSIX-atomic
```

`main()` computes `status_path = runtime / "status.json"` and passes it to `_heartbeat`. The test for `_heartbeat` (`test_heartbeat_logs_mid_prices_and_warns_on_zero_books`) is extended to verify that when `status_path` is given the file is written with the correct shape.

---

## File Structure

```
dashboard/
  __init__.py          empty
  readers.py           pure functions — read runtime files, return plain dicts/dataclasses
  panels.py            Streamlit rendering — one function per panel, calls readers
  app.py               entry point — layout, auto-refresh, CLI args, kill-switch action

.streamlit/
  config.toml          [server] address = "localhost"

tests/
  test_dashboard_readers.py   tests for readers.py only (no Streamlit)
  fixtures/
    sample_ledger.jsonl       25–30 representative records
    sample_risk_state.json
    sample_killswitch.json
    sample_status.json
```

---

## `dashboard/readers.py`

All functions accept a `runtime: Path` argument. All return plain Python dicts or lists — no Streamlit, no Plotly, no Pandas.

```python
def read_ledger(runtime: Path) -> list[dict]
    # Returns all records from ledger.jsonl, [] if missing.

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
    # Returns latest runtime/reviews/<date>/proposal.json by date sort, None if none exist.

def equity_curve(records: list[dict]) -> list[tuple[int, float]]
    # From ledger records: returns [(ts_ms, equity)] — one point per candle close (mark record).
    # Algorithm:
    #   1. Find risk_state_restored for starting cash and positions.
    #   2. Replay fill records in ts order to maintain a running cash balance and
    #      positions dict (buy: cash -= qty*price, pos[sym] += qty;
    #                       sell: cash += qty*price, pos[sym] -= qty).
    #   3. At each mark record: equity = cash + sum(pos[sym] * mid for sym with a mark).
    # Returns [(mark.ts, equity)] in ts order. Returns [] if no risk_state_restored.

def rejection_reason_counts(records: list[dict]) -> dict[str, int]
    # From decision records with verdict=="reject": count each reason string.
    # Returns {"reason_text": count, ...} sorted by count descending.

def fill_markers(records: list[dict]) -> list[dict]
    # From fill records: [{"symbol", "side", "price", "ts", "reason"}, ...]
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

import argparse, os, json, time
from pathlib import Path
import streamlit as st
from streamlit_autorefresh import st_autorefresh
from dashboard import panels, readers

def _parse_args() -> Path:
    # Streamlit passes everything after "--" as the app's argv at sys.argv[1:].
    # argparse with --runtime (str, default "runtime/live_paper") → return Path(args.runtime).
    ...

def _trip_killswitch(runtime: Path) -> None:
    # Atomic write: {"armed": True, "tripped": True, "reason": "operator-dashboard", "ts": <now_ms>}
    ...

def main() -> None:
    st.set_page_config(page_title="hive-trader", layout="wide")
    st_autorefresh(interval=10_000, key="refresh")
    runtime = _parse_args()
    limits = json.loads((Path("config/limits.json")).read_text())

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
        text = st.sidebar.text_input("Type CONFIRM to proceed")
        if st.sidebar.button("Confirm trip", type="primary") and text == "CONFIRM":
            _trip_killswitch(runtime)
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
- **Feed** — `"BTC {age}ms | SOL {age}ms"` from `status["symbols"][sym]["last_book_ts_ms"]`
- **Kill switch** — `"armed / ok"` (green) / `"TRIPPED"` (red) / `"not armed"` (orange)

### Equity curve
Plotly `go.Figure` with:
- A line trace: `equity_curve(records)` — `(ts_ms, equity)` pairs
- Horizontal dashed line at `start_equity * (1 - limits["risk"]["max_daily_loss"])`
- Horizontal dashed line at `start_equity * (1 - limits["risk"]["max_drawdown"])`
- Current equity dot from `read_risk_state(runtime)` at `saved_at`
- X axis: datetime (convert ts_ms with `pd.to_datetime(ts, unit="ms")`)

### Price charts
Plotly `go.Figure` per symbol with:
- Line trace: `mark` records filtered to `symbol` — `(ts, mid)`
- Scatter trace (triangles up, green) for buy fills (entry)
- Scatter trace (triangles down, red) for sell fills (entry)
- Scatter trace (small circles, pale) for stop/take exits (`fill.reason in ("stop", "take", "flatten")`)

### Decisions table + rejection bar chart
`st.columns(2)`:
- Left: `st.dataframe` of last 50 `decision` records, columns: `ts`, `symbol`, `verdict`, `p_calibrated`, `reasons` (joined with "; ")
- Right: Plotly horizontal bar chart of `rejection_reason_counts(records)` — reason on Y, count on X

### Positions
`st.dataframe` built from `risk_state["positions"]`:
- Columns: symbol, qty, avg_px, current_mid (from `status`), unrealised_pnl (qty × (mid - avg_px)), stop_px, take_px
- `st.empty()` with text "No open positions" if dict is empty

### Brier + calibration
`read_latest_review(runtime)` → if None: `st.info("No nightly review yet")`.
Otherwise:
- `st.metric("Brier skill", f"{review['brier_skill']:.4f}")` + `st.metric("Outcomes scored", review["n_outcomes"])`
- Plotly scatter: X = `mean_p`, Y = `freq` per reliability bin, plus a dashed diagonal (perfect calibration line). Axis labels "Forecast probability" / "Observed frequency".

### Escalations
`read_open_escalations(runtime)` → `st.dataframe` with columns: ticket_id, symbol, ts (datetime), reasons (joined). Zero-row table renders as "No open escalations" via `st.info` before rendering.

---

## Tests (`tests/test_dashboard_readers.py`)

All tests use the sample fixtures. No mocking of file I/O — just `tmp_path` copies of fixtures.

| Test | Assertion |
|---|---|
| `test_read_ledger_returns_all_records` | Count matches fixture line count |
| `test_equity_curve_starts_at_initial_equity` | First point == `risk_state_restored.equity` |
| `test_equity_curve_reflects_fills` | After a buy and sell fill, equity is different from start |
| `test_rejection_reason_counts` | Known reason in fixture appears with correct count |
| `test_read_risk_state_positions` | Known position in fixture is returned |
| `test_read_killswitch_unarmed_treated_as_tripped` | `read_killswitch` on missing file returns tripped |
| `test_read_status_fresh` | `ts_ms` < 90s ago → not stale |
| `test_read_status_stale` | `ts_ms` > 90s ago → stale |
| `test_layering_dashboard_no_execution_imports` | No `hive_trader.execution` import in `dashboard/` |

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
