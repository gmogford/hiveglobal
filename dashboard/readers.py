"""Read-only access to the runner's files. Stdlib only: no Streamlit, Plotly or Pandas."""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

STALE_AFTER_MS = 90_000  # one 60 s heartbeat interval plus 30 s of delay


def _read_json(path: Path) -> dict | None:
    try:
        obj = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


# ---------------------------------------------------------------- files
def read_ledger(runtime: Path) -> list[dict]:
    try:
        lines = (runtime / "ledger.jsonl").read_text().splitlines()
    except FileNotFoundError:
        return []
    records = []
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            if i == len(lines) - 1:
                break  # the loop is mid-append; the next refresh picks it up
            raise
    return records


def read_risk_state(runtime: Path) -> dict | None:
    return _read_json(runtime / "risk_state.json")


def read_killswitch(runtime: Path) -> dict:
    """Fail closed, by the same rules as hive_trader.risk.KillSwitch."""
    st = _read_json(runtime / "killswitch.json")
    if st is None:
        return {"armed": False, "tripped": True, "reason": "unreadable"}
    return {"armed": st.get("armed") is True, "tripped": st.get("tripped", True) is not False,
            "reason": str(st.get("reason", ""))}


def read_status(runtime: Path) -> dict | None:
    return _read_json(runtime / "status.json")


def is_stale(status: dict, now_ms: int) -> bool:
    return now_ms - status["ts_ms"] > STALE_AFTER_MS


def read_open_escalations(runtime: Path) -> list[dict]:
    paths = sorted((runtime / "escalations" / "open").glob("*.json"))
    return [t for t in map(_read_json, paths) if t is not None]


def read_latest_review(runtime: Path) -> dict | None:
    """Reviews are shared by every run, in a folder beside the run folder."""
    for path in sorted((runtime.parent / "reviews").glob("*/proposal.json"), reverse=True):
        review = _read_json(path)
        if review is not None:
            return review
    return None


# ---------------------------------------------------------------- derived
def equity_curve(records: list[dict], start_equity: float) -> tuple[list[tuple[int, float]], float]:
    """Replay fills over marks. Returns ([(ts_ms, equity)], final_cash), one point per candle.

    Restarts resume the same book, so risk_state_restored records are ignored.
    """
    cash = start_equity
    qty: dict[str, float] = {}
    marks: dict[str, float] = {}
    points: dict[int, float] = {}
    for r in records:
        if r["kind"] == "fill":
            f = r["fill"]
            signed = f["qty"] if f["side"] == "buy" else -f["qty"]
            cash -= signed * f["px"] + f["fee"]
            qty[f["symbol"]] = qty.get(f["symbol"], 0.0) + signed
            marks.setdefault(f["symbol"], f["px"])
        elif r["kind"] == "mark":
            marks[r["symbol"]] = r["mid"]
            # Marks for one candle share a ts, so the last one overwrites partial values.
            points[r["ts"]] = cash + sum(q * marks[s] for s, q in qty.items())
    return list(points.items()), cash


def current_equity(risk_state: dict, status: dict | None) -> tuple[int, float]:
    """Saved book valued at the latest heartbeat mids, or at its saved marks if any are missing."""
    held = {s: p for s, p in risk_state["positions"].items() if p["qty"]}
    mids = {s: v.get("mid") for s, v in (status or {}).get("symbols", {}).items()}
    if status and all(mids.get(s) is not None for s in held):
        ts = status["ts_ms"]
    else:
        ts = risk_state["saved_at"]
        mids = {s: risk_state["marks"].get(s, p["avg_px"]) for s, p in held.items()}
    return ts, risk_state["cash"] + sum(p["qty"] * mids[s] for s, p in held.items())


def rejection_reason_counts(records: list[dict]) -> dict[str, int]:
    """Count by first word, as the nightly review does: full reasons embed live numbers."""
    counts = Counter(reason.split(" ")[0] for r in records
                     if r["kind"] == "decision" and r["decision"]["verdict"] == "reject"
                     for reason in r["decision"]["reasons"])
    return dict(counts.most_common())


def fill_markers(records: list[dict]) -> list[dict]:
    """Fills carry no reason; it comes from the order with the same client_id."""
    reasons = {r["order"]["client_id"]: r["order"]["reason"] for r in records if r["kind"] == "order"}
    return [{"symbol": f["symbol"], "side": f["side"], "price": f["px"], "ts": r["ts"],
             "reason": reasons.get(f["client_id"], "unknown")}
            for r in records if r["kind"] == "fill" for f in (r["fill"],)]
