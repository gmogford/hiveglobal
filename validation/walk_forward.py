"""Purged walk-forward validation: the only route by which a sleeve may reach the shadow book.

    |------------ train ------------|-- purge --|-- embargo --|---- test ----|

Training always precedes its test fold. The purge drops bars whose label window runs past the
start of the embargo; the embargo then keeps a further `embargo` bars unused, so serially
correlated bars next to the fold cannot leak into training. An embargo of 0 is an error.

Gates, all required: positive out-of-sample expectancy at 1x and 2x fees + slippage, and
correlation below 0.35 with every approved sleeve.
"""
from __future__ import annotations

import math
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from statistics import StatisticsError, correlation

STRESS_MULTIPLIER = 2.0
MAX_SLEEVE_CORRELATION = 0.35
MIN_ACTIVE_BARS = 30


class LeakageError(AssertionError):
    """A training bar, or its label window, touches the embargo gap or the test fold."""


def _whole(name: str, value: int, minimum: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}, got {value!r}")


@dataclass(frozen=True)
class Fold:
    train: tuple[int, ...]
    embargo: range
    test: range


@dataclass(frozen=True)
class PurgedWalkForward:
    """n_folds consecutive test blocks at the end of the sample.

    label_horizon: the label of bar i depends on bars up to and including i + label_horizon.
    max_train: None for an expanding window, otherwise keep only the most recent max_train bars.
    """
    n_folds: int
    test_size: int
    embargo: int
    label_horizon: int = 1
    min_train: int = 1
    max_train: int | None = None

    def __post_init__(self) -> None:
        _whole("n_folds", self.n_folds, 1)
        _whole("test_size", self.test_size, 1)
        _whole("embargo", self.embargo, 1)  # mandatory
        _whole("label_horizon", self.label_horizon, 0)
        _whole("min_train", self.min_train, 1)
        if self.max_train is not None:
            _whole("max_train", self.max_train, self.min_train)

    def split(self, n_bars: int, label_end: Sequence[int] | None = None) -> Iterator[Fold]:
        """Yield folds. `label_end[i]` (last bar the label of i uses) overrides label_horizon."""
        _whole("n_bars", n_bars, 1)
        if label_end is None:
            label_end = [i + self.label_horizon for i in range(n_bars)]
        elif len(label_end) != n_bars or any(not e >= i for i, e in enumerate(label_end)):
            raise ValueError("label_end needs one entry per bar, each >= its own bar index")
        first_test = n_bars - self.n_folds * self.test_size
        for k in range(self.n_folds):
            start = first_test + k * self.test_size
            gap_start = start - self.embargo
            train = tuple(i for i in range(max(0, gap_start)) if label_end[i] < gap_start)
            if len(train) < self.min_train:
                raise ValueError(f"fold {k}: {len(train)} training bars after purge and embargo, "
                                 f"need {self.min_train}")
            if self.max_train is not None:
                train = train[-self.max_train:]
            fold = Fold(train, range(gap_start, start), range(start, start + self.test_size))
            assert_no_leakage(fold, label_end, self.embargo)
            yield fold


def assert_no_leakage(fold: Fold, label_end: Sequence[int], embargo: int) -> None:
    """Re-derive the guarantee from the fold itself. Raises (not `assert`), so -O cannot strip it."""
    if embargo < 1 or not fold.train or not fold.test:
        raise LeakageError("a fold needs training bars, test bars and an embargo >= 1")
    limit = min(fold.test) - embargo
    for i in fold.train:
        if i >= limit or label_end[i] >= limit:
            raise LeakageError(f"training bar {i} (label ends {label_end[i]}) reaches the gap "
                               f"starting at {limit}")


@dataclass(frozen=True)
class Costs:
    """Per unit of notional traded, one way."""
    fee_bps: float
    slippage_bps: float

    def __post_init__(self) -> None:
        for v in (self.fee_bps, self.slippage_bps):
            # zero would make the 2x stress test vacuous; a maker rebate would make it a bonus
            if not (math.isfinite(v) and v > 0):
                raise ValueError("fee_bps and slippage_bps must both be positive")

    def rate(self, multiplier: float = 1.0) -> float:
        return (self.fee_bps + self.slippage_bps) * multiplier / 1e4


def net_returns(positions: Sequence[float], returns: Sequence[float], costs: Costs,
                multiplier: float = 1.0) -> list[float]:
    """Per-bar returns after cost for a fold that starts and ends flat."""
    if len(positions) != len(returns) or not positions:
        raise ValueError("positions and returns must have the same non-zero length")
    if not all(math.isfinite(x) for x in (*positions, *returns)):
        raise ValueError("positions and returns must be finite")
    rate, held, out = costs.rate(multiplier), 0.0, []
    for pos, ret in zip(positions, returns):
        out.append(pos * ret - abs(pos - held) * rate)
        held = pos
    out[-1] -= abs(held) * rate
    return out


def correlation_gate(candidate: Sequence[float], approved: Mapping[str, Sequence[float]],
                     ) -> tuple[bool, dict[str, float]]:
    """Pass only if correlation < 0.35 with every approved sleeve.

    Signed: a strongly negative correlation diversifies, so it passes. An undefined correlation
    (constant series, misaligned lengths, NaN) is reported as NaN and fails.
    """
    found: dict[str, float] = {}
    for name, series in approved.items():
        try:
            found[name] = correlation(candidate, series)
        except StatisticsError:
            found[name] = math.nan
    return all(c < MAX_SLEEVE_CORRELATION for c in found.values()), found


@dataclass(frozen=True)
class SleeveReport:
    passed: bool
    failures: tuple[str, ...]
    expectancy: float           # mean net return per active bar, base costs
    stressed_expectancy: float  # same, 2x costs
    active_bars: int
    correlations: dict[str, float] = field(default_factory=dict)
    oos_index: tuple[int, ...] = ()
    oos_returns: tuple[float, ...] = ()


# (train bar indices, test bar indices) -> one position in [-1, 1] per test bar
Sleeve = Callable[[Sequence[int], Sequence[int]], Sequence[float]]


def validate_sleeve(sleeve: Sleeve, forward_returns: Sequence[float], splitter: PurgedWalkForward,
                    costs: Costs, approved: Mapping[str, Sequence[float]] | None = None,
                    label_end: Sequence[int] | None = None) -> SleeveReport:
    """Run every gate out of sample.

    forward_returns[t] is the return from t to t+1, earned by the position chosen at t, so the
    harness owns the P&L. `approved` maps sleeve name to net returns on the same bar index.
    The harness cannot see inside `sleeve`: that it only reads features up to each test bar is
    for red-team-skeptic to check.
    """
    n = len(forward_returns)
    if label_end is None and splitter.label_horizon < 1:
        raise ValueError("forward returns look one bar ahead: label_horizon must be >= 1")
    if any(len(s) != n for s in (approved or {}).values()):
        raise ValueError("approved sleeve returns must cover the same bars")

    index: list[int] = []
    active: list[bool] = []
    base: list[float] = []
    stressed: list[float] = []
    for fold in splitter.split(n, label_end):
        positions = list(sleeve(fold.train, fold.test))
        if len(positions) != len(fold.test) or not all(-1 <= p <= 1 for p in positions):
            raise ValueError("sleeve must return one position in [-1, 1] per test bar")
        rets = [forward_returns[i] for i in fold.test]
        base += net_returns(positions, rets, costs)
        stressed += net_returns(positions, rets, costs, STRESS_MULTIPLIER)
        active += [p != 0 for p in positions]
        index += fold.test

    n_active = sum(active)
    expectancy = sum(base) / n_active if n_active else 0.0
    stressed_expectancy = sum(stressed) / n_active if n_active else 0.0
    corr_ok, corrs = correlation_gate(base, {k: [s[i] for i in index] for k, s in (approved or {}).items()})
    failures = []
    if n_active < MIN_ACTIVE_BARS:
        failures.append(f"only {n_active} active out-of-sample bars, need {MIN_ACTIVE_BARS}")
    if not expectancy > 0:
        failures.append("expectancy not positive after costs")
    if not stressed_expectancy > 0:
        failures.append("expectancy not positive at 2x fees and slippage")
    if not corr_ok:
        failures.append(f"correlation with an approved sleeve not below {MAX_SLEEVE_CORRELATION}")
    return SleeveReport(not failures, tuple(failures), expectancy, stressed_expectancy, n_active,
                        corrs, tuple(index), tuple(base))
