"""Proof 1: no training bar, nor its label window, reaches the embargo gap or the test fold."""
import itertools
import math
import random

import pytest

from validation.walk_forward import (Costs, Fold, LeakageError, PurgedWalkForward, assert_no_leakage,
                                     correlation_gate, net_returns, validate_sleeve)

COSTS = Costs(fee_bps=4.5, slippage_bps=3.0)


# ------------------------------------------------------------ leakage
@pytest.mark.parametrize("n_folds,test_size,embargo,horizon,max_train", list(itertools.product(
    (1, 3, 5), (1, 7, 20), (1, 5, 24), (0, 1, 12), (None, 30))))
def test_no_training_bar_leaks_across_embargo(n_folds, test_size, embargo, horizon, max_train):
    folds = list(PurgedWalkForward(n_folds, test_size, embargo, horizon, max_train=max_train).split(200))
    assert len(folds) == n_folds
    for f in folds:
        # Independent brute force: every bar a training label touches, vs every forbidden bar.
        touched = {b for i in f.train for b in range(i, i + horizon + 1)}
        forbidden = set(range(f.test.start - embargo, 200))
        assert f.train and not touched & forbidden
        assert len(f.embargo) == embargo and f.embargo.stop == f.test.start
        # ...and the split is not wasteful: the next bar would have leaked.
        assert max(f.train) + horizon + 1 == f.test.start - embargo
    tested = [i for f in folds for i in f.test]
    assert tested == list(range(200 - n_folds * test_size, 200))


def test_variable_length_labels_are_purged():
    rng = random.Random(7)
    label_end = [i + rng.randint(0, 40) for i in range(300)]
    for f in PurgedWalkForward(4, 25, embargo=10).split(300, label_end):
        gap = f.test.start - 10
        assert max(label_end[i] for i in f.train) < gap
        assert set(f.train) == {i for i in range(gap) if label_end[i] < gap}


@pytest.mark.parametrize("embargo", [0, -1, None, True, 1.5])
def test_embargo_is_mandatory(embargo):
    with pytest.raises(ValueError, match="embargo"):
        PurgedWalkForward(3, 10, embargo=embargo)
    with pytest.raises(TypeError):
        PurgedWalkForward(3, 10)


@pytest.mark.parametrize("train,label_end_of_last", [
    ((0, 1, 15), 15),   # bar inside the embargo
    ((0, 1, 20), 20),   # bar inside the test fold
    ((0, 1, 25), 25),   # bar after the test fold
    ((0, 1, 9), 10),    # label reaches the first embargo bar
])
def test_leak_detector_catches_planted_leaks(train, label_end_of_last):
    label_end = list(range(30))
    label_end[train[-1]] = label_end_of_last
    with pytest.raises(LeakageError):
        assert_no_leakage(Fold(train, range(10, 20), range(20, 25)), label_end, embargo=10)


def test_too_little_history_is_an_error_not_a_thin_fold():
    with pytest.raises(ValueError, match="training bars"):
        list(PurgedWalkForward(3, 10, embargo=20, min_train=10).split(50))
    with pytest.raises(ValueError):
        list(PurgedWalkForward(1, 10, embargo=1).split(30, label_end=[0] * 30))


# ------------------------------------------------------------ costs
def test_costs_charged_on_entry_flip_and_exit():
    rate = 7.5e-4
    assert net_returns([1, 1, -1], [0, 0, 0], COSTS) == pytest.approx([-rate, 0, -2 * rate - rate])
    assert sum(net_returns([1, 1, -1], [0, 0, 0], COSTS, 2.0)) == pytest.approx(-8 * rate)


@pytest.mark.parametrize("fee,slip", [(0, 3), (4.5, 0), (-1, 3), (math.nan, 3)])
def test_free_trading_is_refused(fee, slip):
    with pytest.raises(ValueError):
        Costs(fee, slip)


# ------------------------------------------------------------ gates
SPLIT = PurgedWalkForward(4, 50, embargo=5, label_horizon=1)


def _alternating(edge):
    """Trade every other bar; each trade grosses `edge` and pays a 15 bps round trip."""
    def sleeve(train, test):
        return [1.0 if i % 2 else 0.0 for i in test]
    return sleeve, [edge + (1e-4 if i % 4 == 1 else -1e-4) if i % 2 else 0.0 for i in range(400)]


def test_good_sleeve_passes():
    r = validate_sleeve(*_alternating(0.0040), SPLIT, COSTS)
    assert r.passed and r.active_bars == 100
    assert r.expectancy == pytest.approx(0.0025) and r.stressed_expectancy == pytest.approx(0.0010)


def test_edge_that_dies_at_double_costs_fails():
    r = validate_sleeve(*_alternating(0.0020), SPLIT, COSTS)
    assert r.expectancy > 0 > r.stressed_expectancy
    assert not r.passed and r.failures == ("expectancy not positive at 2x fees and slippage",)


def test_idle_sleeve_and_bad_positions():
    assert not validate_sleeve(lambda tr, te: [0.0] * len(te), [0.0] * 400, SPLIT, COSTS).passed
    for bad in (2.0, math.nan):
        with pytest.raises(ValueError):
            validate_sleeve(lambda tr, te: [bad] * len(te), [0.0] * 400, SPLIT, COSTS)


def test_zero_horizon_cannot_be_used_with_forward_returns():
    with pytest.raises(ValueError, match="label_horizon"):
        validate_sleeve(*_alternating(0.004), PurgedWalkForward(4, 50, 5, label_horizon=0), COSTS)


def _pair_with_correlation(rho):
    x = [1, 1, -1, -1] * 25
    z = [1, -1, 1, -1] * 25  # orthogonal to x, same variance
    return x, [rho * a + math.sqrt(1 - rho * rho) * b for a, b in zip(x, z)]


@pytest.mark.parametrize("rho,ok", [(0.34, True), (0.36, False), (1.0, False), (-0.9, True)])
def test_correlation_gate(rho, ok):
    x, y = _pair_with_correlation(rho)
    passed, found = correlation_gate(x, {"a": y})
    assert passed is ok and found["a"] == pytest.approx(rho)


def test_correlation_fails_closed_and_checks_every_sleeve():
    x, y = _pair_with_correlation(0.0)
    assert correlation_gate(x, {"flat": [0.0] * 100})[0] is False
    assert correlation_gate(x, {"short": y[:50]})[0] is False
    assert correlation_gate(x, {"ok": y, "clone": x})[0] is False


def test_clone_of_approved_sleeve_is_rejected_end_to_end():
    sleeve, rets = _alternating(0.0040)
    first = validate_sleeve(sleeve, rets, SPLIT, COSTS)
    book = [0.0] * len(rets)
    for i, v in zip(first.oos_index, first.oos_returns):
        book[i] = v
    again = validate_sleeve(sleeve, rets, SPLIT, COSTS, approved={"first": book})
    assert not again.passed and again.correlations["first"] == pytest.approx(1.0)
