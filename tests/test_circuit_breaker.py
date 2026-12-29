"""Proof 2: RED writes LOCKED_BY_BREAKER and survives restarts until a human deletes the file."""
import inspect
import json
import math
import os
import subprocess
import sys
from pathlib import Path

import pytest

from kernel import circuit_breaker as cb
from kernel.circuit_breaker import (RECOVERY_MS, BreakerStorageError, CircuitBreaker, Reading, State,
                                    capped_position_fraction)

ROOT = Path(__file__).resolve().parent.parent
T0 = 20_000 * cb.UTC_DAY_MS


def tripped(d):
    b = CircuitBreaker(d)
    b.evaluate(Reading(T0, 100.0))
    assert b.evaluate(Reading(T0 + 1, 90.0)).state is State.RED
    return b


# ------------------------------------------------------------ the lock
def test_red_writes_lock_and_flattens(tmp_path):
    b = tripped(tmp_path)
    body = json.loads(b.lock_path.read_text())
    assert b.lock_path.name == "LOCKED_BY_BREAKER" and body["high_water_mark"] == 100.0
    assert any("drawdown" in r for r in body["reasons"])
    v = b.evaluate(Reading(T0 + 2, 200.0))  # a full recovery changes nothing
    assert v.state is State.RED and v.must_flatten and not v.allow_new_risk and v.size_multiplier == 0


def test_restart_stays_red_until_lock_removed(tmp_path):
    tripped(tmp_path)
    for day in range(1, 6):
        b = CircuitBreaker(tmp_path)
        assert b.state is State.RED
        assert b.evaluate(Reading(T0 + day * cb.UTC_DAY_MS, 150.0)).state is State.RED
    os.remove(tmp_path / "LOCKED_BY_BREAKER")  # the human
    b = CircuitBreaker(tmp_path)
    assert b.state is State.GREEN
    assert b.evaluate(Reading(T0 + 9 * cb.UTC_DAY_MS, 90.0)).state is State.GREEN
    assert b.evaluate(Reading(T0 + 9 * cb.UTC_DAY_MS + 1, 81.0)).state is State.RED  # and it can trip again


def test_restart_in_a_separate_process(tmp_path):
    tripped(tmp_path)
    code = "import sys; from kernel.circuit_breaker import CircuitBreaker as C; print(C(sys.argv[1]).state.name)"

    def fresh():
        return subprocess.run([sys.executable, "-c", code, str(tmp_path)], cwd=ROOT, text=True,
                              capture_output=True, check=True).stdout.strip()
    assert fresh() == "RED"
    os.remove(tmp_path / "LOCKED_BY_BREAKER")
    assert fresh() == "GREEN"


def test_removing_lock_without_restart_does_not_clear(tmp_path):
    b = tripped(tmp_path)
    os.remove(b.lock_path)
    for hours in range(1, 100):  # far longer than any YELLOW/ORANGE recovery takes
        assert b.evaluate(Reading(T0 + hours * RECOVERY_MS, 100.0)).state is State.RED


@pytest.mark.parametrize("damage", ["delete", "corrupt", "forge_green"])
def test_lock_wins_over_state_file(tmp_path, damage):
    b = tripped(tmp_path)
    if damage == "delete":
        b.state_path.unlink()
    elif damage == "corrupt":
        b.state_path.write_text("{")
    else:
        b.state_path.write_text(b.state_path.read_text().replace('"RED"', '"GREEN"'))
    assert CircuitBreaker(tmp_path).state is State.RED


@pytest.mark.parametrize("make", [
    lambda p: p.write_text(""),
    lambda p: p.mkdir(),
    lambda p: p.symlink_to("/nonexistent"),
])
def test_any_object_at_lock_path_locks(tmp_path, make):
    make(tmp_path / "LOCKED_BY_BREAKER")
    assert CircuitBreaker(tmp_path).state is State.RED


def test_lock_placed_by_hand_halts_running_desk(tmp_path):
    b = CircuitBreaker(tmp_path)
    b.evaluate(Reading(T0, 100.0))
    b.lock_path.write_text("operator halt")
    assert b.evaluate(Reading(T0 + 1, 100.0)).state is State.RED


def test_lock_is_read_only_and_never_rewritten(tmp_path):
    b = tripped(tmp_path)
    original = b.lock_path.read_bytes()
    assert b.lock_path.stat().st_mode & 0o222 == 0
    b._trip(("second trip",), 1)
    assert b.lock_path.read_bytes() == original


def test_module_never_deletes_files():
    src = inspect.getsource(cb)
    assert not any(w in src for w in ("os.remove", "os.unlink", ".unlink(", "rmtree", "os.rename("))


# ------------------------------------------------------------ storage failures
def test_failed_lock_write_is_not_mistaken_for_human_clearance(tmp_path, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(CircuitBreaker, "_write_lock", lambda *a: False)
        tripped(tmp_path)
    assert not (tmp_path / "LOCKED_BY_BREAKER").exists()
    b = CircuitBreaker(tmp_path)
    assert b.state is State.RED and b.lock_path.exists()


def test_trip_still_returns_red_when_state_cannot_be_saved(tmp_path, monkeypatch):
    b = CircuitBreaker(tmp_path)
    b.evaluate(Reading(T0, 100.0))

    def fail(self):
        raise BreakerStorageError("disk full")
    monkeypatch.setattr(CircuitBreaker, "_save", fail)
    assert b.evaluate(Reading(T0 + 1, 80.0)).must_flatten
    monkeypatch.undo()
    assert CircuitBreaker(tmp_path).state is State.RED


def test_unwritable_directory_refuses_to_start(tmp_path):
    (tmp_path / "f").write_text("")
    with pytest.raises(BreakerStorageError):
        CircuitBreaker(tmp_path / "f")


@pytest.mark.parametrize("text", ["", "{", "[]", "{}", '{"version": 99}'])
def test_corrupt_state_locks_then_clears_cleanly(tmp_path, text):
    (tmp_path / cb.STATE_NAME).write_text(text)
    assert CircuitBreaker(tmp_path).state is State.RED
    assert CircuitBreaker(tmp_path).state is State.RED
    os.remove(tmp_path / "LOCKED_BY_BREAKER")
    assert CircuitBreaker(tmp_path).state is State.GREEN


# ------------------------------------------------------------ state machine
@pytest.mark.parametrize("metric", list(cb.THRESHOLDS))
@pytest.mark.parametrize("level", [1, 2, 3])
def test_each_threshold_is_inclusive(tmp_path, metric, level):
    b = CircuitBreaker(tmp_path)
    b.evaluate(Reading(T0, 100.0))
    x = cb.THRESHOLDS[metric][level - 1]
    if metric == "drawdown":      # next day at a loss, so only drawdown sees it
        r = Reading(T0 + cb.UTC_DAY_MS, 100.0 * (1 - x))
    elif metric == "daily_loss":
        r = Reading(T0 + 1, 100.0 * (1 - x))
    else:
        r = Reading(T0 + 1, 100.0, **{metric: x})
    assert b.evaluate(r).state is State(level)


def test_actions_per_state(tmp_path):
    b = CircuitBreaker(tmp_path)
    seen = []
    for i, losses in enumerate((0, 3, 5, 8)):
        v = b.evaluate(Reading(T0 + i, 100.0, consecutive_losses=losses))
        seen.append((v.state.name, v.size_multiplier, v.allow_new_risk, v.must_flatten))
    assert seen == [("GREEN", 1.0, True, False), ("YELLOW", 0.5, True, False),
                    ("ORANGE", 0.0, False, False), ("RED", 0.0, False, True)]


def test_recovery_is_slow_and_one_level_at_a_time(tmp_path):
    b = CircuitBreaker(tmp_path)
    b.evaluate(Reading(T0, 100.0, consecutive_losses=5))

    def at(ms, losses=0):
        return b.evaluate(Reading(T0 + ms, 100.0, consecutive_losses=losses)).state
    assert at(1) is State.ORANGE
    assert at(RECOVERY_MS) is State.ORANGE       # 1 ms short of an hour of calm
    assert at(RECOVERY_MS + 1) is State.YELLOW
    assert at(RECOVERY_MS + 2, 3) is State.YELLOW  # relapse resets the clock
    assert at(2 * RECOVERY_MS + 1) is State.YELLOW
    assert at(3 * RECOVERY_MS + 1) is State.GREEN


def test_restart_keeps_level_and_baselines(tmp_path):
    b = CircuitBreaker(tmp_path)
    b.evaluate(Reading(T0, 100.0))
    b.evaluate(Reading(T0 + cb.UTC_DAY_MS, 95.0))
    b = CircuitBreaker(tmp_path)
    assert b.state is State.YELLOW
    v = b.evaluate(Reading(T0 + cb.UTC_DAY_MS + 1, 90.0))
    assert v.state is State.RED and any("drawdown=0.1" in r for r in v.reasons)


def test_clock_stepping_back_does_not_reset_daily_loss(tmp_path):
    b = CircuitBreaker(tmp_path)
    b.evaluate(Reading(T0, 100.0))
    b.evaluate(Reading(T0 - cb.UTC_DAY_MS, 98.5))
    assert b.evaluate(Reading(T0 + 1, 98.0)).state is State.RED


@pytest.mark.parametrize("r", [Reading(T0 + 1, math.nan), Reading(T0 + 1, math.inf),
                               Reading(T0 + 1, 100.0, data_age_s=math.nan),
                               Reading(T0 + 1, 100.0, data_age_s=-5)])
def test_unusable_input_stops_new_risk_and_keeps_baselines(tmp_path, r):
    b = CircuitBreaker(tmp_path)
    b.evaluate(Reading(T0, 100.0))
    assert b.evaluate(r).state is State.ORANGE
    assert b._hwm == 100.0


def test_zero_equity_is_red(tmp_path):
    assert CircuitBreaker(tmp_path).evaluate(Reading(T0, 0.0)).state is State.RED


# ------------------------------------------------------------ sizing caps
def test_sizing_caps():
    # Kelly .55 - .45/1 = .10; quarter = 2.5% -> the 1% stop-risk cap binds: .01/.02
    assert capped_position_fraction(0.55, 1.0, 0.02, State.GREEN) == pytest.approx(0.5)
    # Kelly .02; quarter = 0.5% -> Kelly binds
    assert capped_position_fraction(0.51, 1.0, 0.02, State.GREEN) == pytest.approx(0.25)
    assert capped_position_fraction(0.55, 1.0, 0.02, State.YELLOW) == pytest.approx(0.25)
    for s in (State.ORANGE, State.RED):
        assert capped_position_fraction(0.55, 1.0, 0.02, s) == 0
    for bad in [(0.4, 1, .02), (math.nan, 1, .02), (.6, 1, 0), (1.0, 1, .02), (.6, -1, .02)]:
        assert capped_position_fraction(*bad, State.GREEN) == 0


def test_caps_hold_over_a_grid():
    for p in range(1, 100, 7):
        for b in (0.5, 1, 2, 10):
            for stop in (0.001, 0.01, 0.1, 1.0):
                f = capped_position_fraction(p / 100, b, stop, State.GREEN)
                kelly = max(0.0, p / 100 - (1 - p / 100) / b)
                assert 0 <= f * stop <= min(0.01, 0.25 * kelly) + 1e-12
