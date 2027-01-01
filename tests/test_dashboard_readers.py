"""Tests for dashboard/readers.py. Stdlib only: no Streamlit needed."""
import ast
import json
import shutil
from pathlib import Path

import pytest

from dashboard import readers

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures"
T0 = 1798757400000
CANDLE = 300_000


@pytest.fixture
def runtime(tmp_path):
    rt = tmp_path / "runtime" / "live_paper"
    rt.mkdir(parents=True)
    for name in ("ledger.jsonl", "risk_state.json", "killswitch.json", "status.json"):
        shutil.copy(FIX / f"sample_{name}", rt / name)
    return rt


def _mark(sym, mid, ts):
    return {"kind": "mark", "symbol": sym, "mid": mid, "ts": ts}


def _fill(sym, side, qty, px, fee, ts):
    return {"kind": "fill", "ts": ts, "equity": 0.0, "fill": {
        "client_id": f"c{ts}", "symbol": sym, "side": side, "qty": qty, "px": px, "fee": fee}}


# ---------------------------------------------------------------- ledger
def test_read_ledger_returns_all_records(runtime):
    n = len((FIX / "sample_ledger.jsonl").read_text().splitlines())
    assert len(readers.read_ledger(runtime)) == n


def test_read_ledger_missing_returns_empty(tmp_path):
    assert readers.read_ledger(tmp_path) == []


def test_read_ledger_skips_partial_final_line(runtime):
    before = readers.read_ledger(runtime)
    with (runtime / "ledger.jsonl").open("a") as fh:
        fh.write('{"kind":"mark","mid":493')
    assert readers.read_ledger(runtime) == before


def test_read_ledger_raises_on_corrupt_middle_line(runtime):
    p = runtime / "ledger.jsonl"
    p.write_text("{broken\n" + p.read_text())
    with pytest.raises(json.JSONDecodeError):
        readers.read_ledger(runtime)


# ---------------------------------------------------------------- equity
def test_equity_curve_starts_at_start_equity():
    points, cash = readers.equity_curve([_mark("BTC", 50_000.0, 1)], 10_000.0)
    assert points == [(1, 10_000.0)]
    assert cash == 10_000.0


def test_equity_curve_no_marks():
    assert readers.equity_curve([], 10_000.0) == ([], 10_000.0)


def test_equity_curve_includes_fees():
    recs = [_mark("BTC", 100.0, 1), _fill("BTC", "buy", 2.0, 100.0, 1.0, 2), _mark("BTC", 110.0, 3),
            _fill("BTC", "sell", 2.0, 110.0, 1.5, 4), _mark("BTC", 500.0, 5)]
    points, cash = readers.equity_curve(recs, 1_000.0)
    assert points == [(1, 1000.0), (3, 1019.0), (5, 1017.5)]
    assert cash == 1017.5


def test_equity_curve_handles_short():
    recs = [_mark("SOL", 100.0, 1), _fill("SOL", "sell", 1.0, 100.0, 0.0, 2), _mark("SOL", 90.0, 3)]
    assert readers.equity_curve(recs, 1_000.0)[0][-1] == (3, 1010.0)


def test_equity_curve_survives_restart(runtime):
    recs = readers.read_ledger(runtime)
    without = [r for r in recs if r["kind"] != "risk_state_restored"]
    assert len(without) < len(recs)
    assert readers.equity_curve(recs, 10_000.0) == readers.equity_curve(without, 10_000.0)


def test_equity_curve_one_point_per_candle(runtime):
    points, cash = readers.equity_curve(readers.read_ledger(runtime), 10_000.0)
    assert [t for t, _ in points] == [T0 + i * CANDLE for i in range(4)]
    assert [e for _, e in points] == pytest.approx([10_000.0, 10_000.0, 10_007.55, 9_991.89])
    assert cash == pytest.approx(readers.read_risk_state(runtime)["cash"])


def test_current_equity_uses_status_mids(runtime):
    status = readers.read_status(runtime)
    ts, eq = readers.current_equity(readers.read_risk_state(runtime), status)
    assert ts == status["ts_ms"]
    assert eq == pytest.approx(10_481.89 - 5 * 97.5)


@pytest.mark.parametrize("status", [None, {"ts_ms": 9, "symbols": {"SOL": {"mid": None}}}])
def test_current_equity_falls_back_to_saved_marks(runtime, status):
    rs = readers.read_risk_state(runtime)
    ts, eq = readers.current_equity(rs, status)
    assert ts == rs["saved_at"]
    assert eq == pytest.approx(10_481.89 - 5 * 98.9)


# ---------------------------------------------------------------- decisions and fills
def test_rejection_reason_counts(runtime):
    counts = readers.rejection_reason_counts(readers.read_ledger(runtime))
    assert counts == {"p_cal": 3, "already_positioned": 2, "no_vol_estimate": 1}
    assert list(counts) == ["p_cal", "already_positioned", "no_vol_estimate"]


def test_fill_markers_join_order_reason(runtime):
    got = [(m["symbol"], m["side"], m["price"], m["reason"])
           for m in readers.fill_markers(readers.read_ledger(runtime))]
    assert got == [("BTC", "buy", 50100.0, "entry"), ("SOL", "sell", 99.0, "entry"),
                   ("BTC", "sell", 49500.0, "stop")]


# ---------------------------------------------------------------- state files
def test_read_risk_state_positions(runtime):
    assert readers.read_risk_state(runtime)["positions"]["SOL"]["qty"] == -5.0


def test_read_risk_state_missing(tmp_path):
    assert readers.read_risk_state(tmp_path) is None


def test_read_killswitch_ok(runtime):
    assert readers.read_killswitch(runtime) == {"armed": True, "tripped": False, "reason": ""}


def test_read_killswitch_missing_treated_as_tripped(tmp_path):
    assert readers.read_killswitch(tmp_path) == {"armed": False, "tripped": True, "reason": "unreadable"}


@pytest.mark.parametrize("text", ["{oops", "[]", '{"armed": true}'])
def test_read_killswitch_malformed_treated_as_tripped(tmp_path, text):
    (tmp_path / "killswitch.json").write_text(text)
    assert readers.read_killswitch(tmp_path)["tripped"] is True


def test_read_status_missing(tmp_path):
    assert readers.read_status(tmp_path) is None


def test_read_status_fresh(runtime):
    st = readers.read_status(runtime)
    assert readers.is_stale(st, st["ts_ms"] + 89_000) is False


def test_read_status_stale(runtime):
    st = readers.read_status(runtime)
    assert readers.is_stale(st, st["ts_ms"] + 91_000) is True


def test_read_open_escalations(runtime):
    d = runtime / "escalations" / "open"
    d.mkdir(parents=True)
    ticket = {"id": "BTC-1", "symbol": "BTC", "ts": 1, "reasons": ["x"], "context": {}}
    (d / "BTC-1.json").write_text(json.dumps(ticket))
    assert readers.read_open_escalations(runtime) == [ticket]


def test_read_open_escalations_none(tmp_path):
    assert readers.read_open_escalations(tmp_path) == []


def test_read_latest_review_path_and_shape(runtime):
    for date in ("2026-12-31", "2027-01-01"):
        d = runtime.parent / "reviews" / date
        d.mkdir(parents=True)
        prop = json.loads((FIX / "sample_proposal.json").read_text())
        (d / "proposal.json").write_text(json.dumps({**prop, "date": date}))
    review = readers.read_latest_review(runtime)
    assert review["date"] == "2027-01-01"
    assert review["evidence"]["brier_skill_independent"] == 0.038


def test_read_latest_review_none(runtime):
    assert readers.read_latest_review(runtime) is None


# ---------------------------------------------------------------- layering
def test_layering_dashboard_no_execution_imports():
    files = list((ROOT / "dashboard").rglob("*.py"))
    assert files
    for f in files:
        for node in ast.walk(ast.parse(f.read_text())):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
            for n in names:
                assert not n.startswith("hive_trader.execution"), f"{f.name} imports {n}"
