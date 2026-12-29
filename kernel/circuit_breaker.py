"""Loop 3: deterministic circuit breaker. No model output reaches this module.

    GREEN   normal sizing
    YELLOW  half sizing
    ORANGE  no new risk, reduce-only
    RED     flatten, write LOCKED_BY_BREAKER, stay RED

Escalation is immediate and may skip levels. Recovery from YELLOW/ORANGE is one level per
RECOVERY_MS of continuously calmer readings. RED never recovers by itself: a human deletes the
lock file AND restarts the process. No function here deletes the lock.

Thresholds are constants, not config, so changing one means changing this file, which
scripts/guard_sandbox.py forbids to agents.
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path

LOCK_NAME = "LOCKED_BY_BREAKER"
STATE_NAME = "breaker_state.json"
STATE_VERSION = 1
UTC_DAY_MS = 86_400_000
RECOVERY_MS = 3_600_000

# Desk-wide sizing caps (CLAUDE.md, articles 3 and 4).
MAX_KELLY_FRACTION = 0.25
MAX_STOP_RISK = 0.01


class State(IntEnum):
    GREEN = 0
    YELLOW = 1
    ORANGE = 2
    RED = 3


SIZE_MULTIPLIER = {State.GREEN: 1.0, State.YELLOW: 0.5, State.ORANGE: 0.0, State.RED: 0.0}

# metric -> (YELLOW, ORANGE, RED); a reading at or above a threshold is in that level.
# The RED loss levels equal hive_trader's max_drawdown and max_daily_loss.
THRESHOLDS = {
    "drawdown": (0.04, 0.07, 0.10),
    "daily_loss": (0.01, 0.015, 0.02),
    "consecutive_losses": (3, 5, 8),
    "data_age_s": (10.0, 60.0, 300.0),
}
_EPS = 1e-12  # so 1 - 90/100 counts as a 10% drawdown despite float rounding


@dataclass(frozen=True)
class Reading:
    ts_ms: int
    equity: float
    consecutive_losses: int = 0
    data_age_s: float = 0.0


@dataclass(frozen=True)
class Verdict:
    state: State
    reasons: tuple[str, ...]

    @property
    def size_multiplier(self) -> float:
        return SIZE_MULTIPLIER[self.state]

    @property
    def allow_new_risk(self) -> bool:
        return self.state < State.ORANGE

    @property
    def must_flatten(self) -> bool:
        return self.state is State.RED


class BreakerStorageError(RuntimeError):
    """State cannot be persisted, so a trip might not survive a restart. Do not trade."""


class CircuitBreaker:
    def __init__(self, state_dir: str | Path) -> None:
        self.dir = Path(state_dir)
        self.lock_path = self.dir / LOCK_NAME
        self.state_path = self.dir / STATE_NAME
        self._state = State.GREEN
        self._reasons: tuple[str, ...] = ()
        self._hwm: float | None = None
        self._day: int | None = None
        self._day_start: float | None = None
        self._calm_since: int | None = None
        self._lock_written = False
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise BreakerStorageError(f"cannot create {self.dir}: {e}") from e
        self._start()

    # ------------------------------------------------------------ public
    @property
    def state(self) -> State:
        return State.RED if self._lock_present() else self._state

    def evaluate(self, r: Reading) -> Verdict:
        """Apply one reading. Same history of readings -> same states."""
        if self._state is State.RED:
            return Verdict(State.RED, self._reasons)
        if self._lock_present():  # lock placed by hand or by another process
            self._latch(("lock file present",))
            return Verdict(State.RED, self._reasons)

        before = self._as_dict()
        target, reasons = self._classify(r)
        if target is State.RED:
            self._trip(reasons, r.ts_ms)
            return Verdict(State.RED, self._reasons)

        if target >= self._state:
            self._state, self._calm_since = target, None
        elif self._calm_since is None:
            self._calm_since = r.ts_ms
        elif r.ts_ms - self._calm_since >= RECOVERY_MS:
            self._state = State(self._state - 1)
            self._calm_since = r.ts_ms if self._state > target else None
        self._reasons = reasons
        if self._as_dict() != before:
            self._save()
        return Verdict(self._state, reasons)

    # ------------------------------------------------------------ classification
    def _classify(self, r: Reading) -> tuple[State, tuple[str, ...]]:
        level, reasons = State.GREEN, []

        def check(metric: str, value: float) -> None:
            nonlocal level
            hit = sum(value >= t - _EPS for t in THRESHOLDS[metric])
            if hit:
                reasons.append(f"{metric}={value:.4g} -> {State(hit).name}")
                level = max(level, State(hit))

        def unusable(metric: str) -> None:
            nonlocal level
            reasons.append(f"{metric} unusable -> ORANGE")
            level = max(level, State.ORANGE)

        # An unreadable number is not evidence of safety: stop adding risk, keep baselines.
        if not math.isfinite(r.equity):
            unusable("equity")
        elif r.equity <= 0:
            reasons.append("equity <= 0 -> RED")
            level = State.RED
        else:
            self._update_baselines(r)
            check("drawdown", 1 - r.equity / self._hwm)
            check("daily_loss", 1 - r.equity / self._day_start)
        for metric in ("consecutive_losses", "data_age_s"):
            value = getattr(r, metric)
            if math.isnan(value) or value < 0:
                unusable(metric)
            else:
                check(metric, value)
        return level, tuple(reasons)

    def _update_baselines(self, r: Reading) -> None:
        day = r.ts_ms // UTC_DAY_MS
        if self._day is None or day > self._day:  # a clock stepping back must not reset the day
            self._day, self._day_start = day, r.equity
        self._hwm = r.equity if self._hwm is None else max(self._hwm, r.equity)

    # ------------------------------------------------------------ latch and lock
    def _latch(self, reasons: tuple[str, ...]) -> None:
        self._state, self._reasons, self._calm_since = State.RED, reasons, None

    def _trip(self, reasons: tuple[str, ...], ts_ms: int | None) -> None:
        self._latch(reasons)  # memory first: holds even if the disk is failing
        self._lock_written = self._write_lock(reasons, ts_ms)
        try:
            self._save()
        except BreakerStorageError:
            # The caller must still get RED so it flattens. Only silent if the lock is on disk.
            if not self._lock_written:
                self._reasons += ("WARNING: trip NOT persisted, do not restart",)

    def _lock_present(self) -> bool:
        try:
            os.lstat(self.lock_path)
        except FileNotFoundError:
            return False
        except OSError:
            return True  # cannot tell -> locked
        return True

    def _write_lock(self, reasons: tuple[str, ...], ts_ms: int | None) -> bool:
        """Create the lock once. O_EXCL: an existing lock (the original evidence) is never rewritten."""
        body = json.dumps({
            "tripped_at_ms": ts_ms, "reasons": list(reasons), "high_water_mark": self._hwm,
            "day_start_equity": self._day_start,
            "to_clear": "Human only: review the loss, delete this file, restart the desk.",
        }, indent=2, sort_keys=True).encode()
        try:
            fd = os.open(self.lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o444)
        except FileExistsError:
            return True
        except OSError:
            return False
        try:  # the file's existence is the lock; an incomplete body does not weaken it
            os.write(fd, body)
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)
        self._sync_dir()
        return True

    def _sync_dir(self) -> None:
        try:
            fd = os.open(self.dir, os.O_RDONLY)
        except OSError:
            return
        try:
            os.fsync(fd)
        except OSError:
            pass
        finally:
            os.close(fd)

    # ------------------------------------------------------------ persistence
    def _as_dict(self) -> dict:
        return {"version": STATE_VERSION, "state": self._state.name, "reasons": list(self._reasons),
                "hwm": self._hwm, "day": self._day, "day_start": self._day_start,
                "calm_since": self._calm_since, "lock_written": self._lock_written}

    def _save(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        try:
            with tmp.open("w") as fh:
                json.dump(self._as_dict(), fh, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.state_path)
        except OSError as e:
            raise BreakerStorageError(f"cannot persist {self.state_path}: {e}") from e
        self._sync_dir()

    def _start(self) -> None:
        saved, corrupt = None, ""
        try:
            saved = self._parse(self.state_path.read_text())
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as e:
            corrupt = f"breaker state unreadable ({type(e).__name__})"

        if saved:
            self._state, self._reasons = saved["state"], saved["reasons"]
            self._hwm, self._day = saved["hwm"], saved["day"]
            self._day_start, self._calm_since = saved["day_start"], saved["calm_since"]
            self._lock_written = saved["lock_written"]

        if self._lock_present():
            self._latch(self._reasons or ("lock file present at startup",))
            self._lock_written = True
            if corrupt:
                self._save()  # else clearing the lock would immediately re-trip on the bad file
        elif corrupt:
            self._trip((corrupt,), None)
        elif self._state is State.RED and not self._lock_written:
            self._trip(self._reasons, None)  # tripped, but the lock never reached disk: not a clearance
        elif self._state is State.RED:
            # The lock was on disk and is gone: a human cleared it. Baselines restart from the next
            # reading, otherwise the old drawdown would re-trip at once.
            self._state, self._reasons = State.GREEN, ()
            self._hwm = self._day = self._day_start = self._calm_since = None
            self._lock_written = False
            self._save()
        else:
            self._save()  # proves the directory is writable before any trading

    @staticmethod
    def _parse(text: str) -> dict:
        d = json.loads(text)
        if d["version"] != STATE_VERSION or not isinstance(d["lock_written"], bool):
            raise ValueError("unsupported state file")
        for k in ("hwm", "day_start"):
            if d[k] is not None and not (math.isfinite(d[k]) and d[k] > 0):
                raise ValueError(k)
        for k in ("day", "calm_since"):
            if d[k] is not None and not isinstance(d[k], int):
                raise ValueError(k)
        if len({d[k] is None for k in ("hwm", "day", "day_start")}) != 1:
            raise ValueError("partial baselines")
        return {**d, "state": State[d["state"]], "reasons": tuple(d["reasons"])}


def capped_position_fraction(win_p: float, payoff_ratio: float, stop_frac: float, state: State) -> float:
    """Largest allowed notional as a fraction of equity.

    min(0.25 x Kelly risk, 1% risk) / stop distance, scaled by the breaker state. For a trade that
    loses `stop_frac` of notional at the stop, Kelly p - (1-p)/b is the fraction of equity to *risk*.
    Unusable inputs or no edge -> 0. This is a ceiling: a venue's tighter limits still apply.
    """
    if not all(math.isfinite(x) for x in (win_p, payoff_ratio, stop_frac)):
        return 0.0
    if not (0 < win_p < 1 and payoff_ratio > 0 and 0 < stop_frac <= 1):
        return 0.0
    kelly = win_p - (1 - win_p) / payoff_ratio
    risk = min(MAX_KELLY_FRACTION * max(0.0, kelly), MAX_STOP_RISK)
    return risk / stop_frac * SIZE_MULTIPLIER[state]
