import json
from pathlib import Path

import pytest


def _write_risk_state(path: Path, positions: dict) -> None:
    state = {"equity": 10000.0, "hwm": 10000.0, "positions": positions, "day_halted": False}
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
    diffs = rec.reconcile(local, {"BTC": 0.05, "SOL": 0.0})
    assert diffs == []


def test_diff_detected_on_mismatch(tmp_path):
    from hive_trader.execution.reconcile import PositionDiff, PositionReconciler
    risk_state = tmp_path / "risk_state.json"
    _write_risk_state(risk_state, {"BTC": {"qty": 0.05, "avg_px": 96000.0}})
    rec = PositionReconciler()
    local = rec.load_local_positions(risk_state)
    diffs = rec.reconcile(local, {"BTC": 0.03})
    assert len(diffs) == 1
    d = diffs[0]
    assert isinstance(d, PositionDiff)
    assert d.symbol == "BTC"
    assert abs(d.local_qty - 0.05) < 1e-9
    assert abs(d.venue_qty - 0.03) < 1e-9
    assert abs(d.abs_diff - 0.02) < 1e-9


def test_symbol_in_venue_but_not_local_is_a_diff(tmp_path):
    from hive_trader.execution.reconcile import PositionReconciler
    risk_state = tmp_path / "risk_state.json"
    _write_risk_state(risk_state, {})
    rec = PositionReconciler()
    local = rec.load_local_positions(risk_state)
    diffs = rec.reconcile(local, {"BTC": 0.01})
    assert len(diffs) == 1
    assert diffs[0].symbol == "BTC"
    assert diffs[0].local_qty == 0.0
    assert abs(diffs[0].venue_qty - 0.01) < 1e-9


def test_missing_risk_state_raises(tmp_path):
    from hive_trader.execution.reconcile import PositionReconciler
    rec = PositionReconciler()
    with pytest.raises(FileNotFoundError):
        rec.load_local_positions(tmp_path / "nonexistent.json")


def test_rounding_noise_below_tolerance_is_not_a_diff(tmp_path):
    from hive_trader.execution.reconcile import TOLERANCE, PositionReconciler
    risk_state = tmp_path / "risk_state.json"
    _write_risk_state(risk_state, {"BTC": {"qty": 0.05, "avg_px": 96000.0}})
    rec = PositionReconciler()
    local = rec.load_local_positions(risk_state)
    diffs = rec.reconcile(local, {"BTC": 0.05 + TOLERANCE / 2})
    assert diffs == []
