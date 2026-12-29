import random
import shutil

import pytest

from radar.regime_radar import Regime
from validation import idea_lab
from validation.idea_lab import (HISTORY, ROOT, Candle, IdeaLab, Refused, breakout_positions, shifted_knobs,
                                 trade_returns, trade_stats)
from validation.walk_forward import Costs, PurgedWalkForward

COSTS = Costs(4.5, 3.0)
SPLIT = PurgedWalkForward(4, 50, embargo=5)
HOUR = 3_600_000


def series(returns, symbol="BTC"):
    out, px = [], 100.0
    for i, r in enumerate([0.0, *returns]):
        new = px * (1 + r)
        out.append(Candle(symbol, (i + 1) * HOUR, px, max(px, new) * 1.001, min(px, new) * 0.999, new))
        px = new
    return out


def rebound_market(n=900, edge=1.0, seed=3):
    """A 2% drop every fourth bar; with edge=1 the next two bars recover most of it."""
    rng = random.Random(seed)
    cycle = [-0.020, 0.013 * edge, 0.007 * edge, 0.0]
    return series([cycle[i % 4] + rng.gauss(0, 0.002) for i in range(n)])


def buy_the_drop(drop):
    def rule(candles):
        return 1 if candles[-1].close / candles[-2].close - 1 < -drop else 0
    return rule


MARKET = rebound_market()
CASES = [(series([0.0, -0.02]), 1), (series([0.0, -0.005]), 0)]
ENTRY = "\n## {id}\n- Edge: forced sellers\n- Regime: {regime}\n- Killed by: no rebound\n- Not a repeat: first\n- Source: test\n"


@pytest.fixture
def lab(tmp_path):
    for d in ("ideas", "reports"):
        shutil.copytree(ROOT / d, tmp_path / d)
    lab = IdeaLab(tmp_path)
    (tmp_path / "reports" / "trials.csv").write_text(",".join(idea_lab.COLUMNS) + "\n")
    with lab.hypotheses.open("a") as fh:
        for i in ("A-1", "A-2"):
            fh.write(ENTRY.format(id=i, regime="VOL_EXPANSION, MEAN_REVERT_CHOP"))
    return lab


def build(lab, idea="A-1", rule=buy_the_drop, params=None, market=MARKET, **kw):
    return lab.build(idea, rule, params or {"drop": 0.012}, market, SPLIT, COSTS, kw.pop("cases", CASES), **kw)


def test_real_edge_passes_both_stages_and_becomes_a_winner(lab):
    r = build(lab)
    assert r.passed, r.failures
    assert not lab.winners()                                  # BUILD alone is not enough
    r = lab.holdout("A-1", buy_the_drop, MARKET, SPLIT, COSTS)
    assert r.passed, r.failures
    cut = int((len(MARKET) - 1) * 0.65)
    assert r.report.oos_index == tuple(range(cut, len(MARKET) - 1))
    w = lab.winners()["A-1"]
    assert w.params == {"drop": 0.012} and w.regimes == (Regime.VOL_EXPANSION, Regime.MEAN_REVERT_CHOP)
    assert w.stats == r.stats and w.stats.expectancy > 0
    assert [x["stage"] for x in lab.rows()] == ["BUILD", "HOLDOUT_OPENED", "HOLDOUT"]


def test_build_never_sees_the_holdout(lab):
    """The rule records the newest candle it was shown, and changing sealed prices changes nothing."""
    seen = []

    def spy(drop):
        rule = buy_the_drop(drop)

        def wrapped(candles):
            seen.append(candles[-1].close_ms)
            return rule(candles)
        return wrapped
    cut = int((len(MARKET) - 1) * 0.65)
    first = build(lab, rule=spy)
    assert HISTORY * HOUR <= max(seen) < MARKET[cut].close_ms
    assert max(first.report.oos_index) + 1 < cut      # even the last return ends on a build price
    altered = MARKET[:cut] + [Candle("BTC", c.close_ms, 5.0, 5.0, 5.0, 5.0) for c in MARKET[cut:]]
    assert build(lab, "A-2", market=altered).report == first.report


def test_no_edge_is_buried_for_good(lab):
    r = build(lab, market=rebound_market(edge=0.0))
    assert not r.passed and "**A-1**" in lab.graveyard.read_text()
    assert lab.rows()[0]["passed"] == "False" and lab.rows()[0]["failures"]
    with pytest.raises(Refused, match="tested already"):
        build(lab)
    with pytest.raises(Refused):
        lab.holdout("A-1", buy_the_drop, MARKET, SPLIT, COSTS)


def test_edge_that_vanishes_in_the_holdout_fails(lab):
    cut = int(900 * 0.65)
    a, b = rebound_market(), rebound_market(edge=0.0)
    rets = [y.close / x.close - 1 for x, y in zip(a, a[1:])][:cut] + [y.close / x.close - 1 for x, y in zip(b, b[1:])][cut:]
    market = series(rets)
    assert build(lab, market=market).passed
    assert not lab.holdout("A-1", buy_the_drop, market, SPLIT, COSTS).passed
    assert not lab.winners() and "HOLDOUT" in lab.graveyard.read_text()


def test_holdout_opens_once_even_after_a_crash(lab, monkeypatch):
    assert build(lab).passed
    with monkeypatch.context() as m:
        m.setattr(IdeaLab, "_gates", lambda *a, **k: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            lab.holdout("A-1", buy_the_drop, MARKET, SPLIT, COSTS)
    with pytest.raises(Refused, match="unopened"):
        lab.holdout("A-1", buy_the_drop, MARKET, SPLIT, COSTS)


def test_holdout_needs_the_frozen_rule_and_data(lab):
    assert build(lab).passed

    def tweaked(drop):
        return buy_the_drop(drop * 1.01)
    with pytest.raises(Refused, match="changed"):
        lab.holdout("A-1", tweaked, MARKET, SPLIT, COSTS)
    with pytest.raises(Refused, match="changed"):
        lab.holdout("A-1", buy_the_drop, MARKET[:-1], SPLIT, COSTS)
    assert lab.holdout("A-1", buy_the_drop, MARKET, SPLIT, COSTS).passed  # a refusal does not spend it


def test_trap_case_kills_a_rule_that_takes_it(lab):
    r = build(lab, params={"drop": 0.001})
    assert r.failures == ("example case 1 handled wrongly",) and "**A-1**" in lab.graveyard.read_text()


def test_fragile_knob_fails(lab):
    def narrow(drop):
        def rule(candles):  # works only when the knob is almost exactly 0.012
            return int(abs(drop - 0.012) < 0.001 and candles[-1].close / candles[-2].close - 1 < -0.012)
        return rule
    r = build(lab, rule=narrow)
    assert not r.passed and [f for f in r.failures if "knobs moved" in f] == list(r.failures)


def test_one_bar_edge_fails_the_delay(lab):
    rng = random.Random(1)
    market = series([[-0.02, 0.02, -0.004, 0.003][i % 4] + rng.gauss(0, 0.001) for i in range(900)])
    assert build(lab, market=market).failures == ("not profitable one bar late at 2x costs",)


def test_market_drift_is_not_an_edge(lab):
    """Being long two bars in three of a rising market makes money, but no more than holding it."""
    rng = random.Random(5)
    market = series([0.004 + rng.gauss(0, 0.004) for _ in range(900)])

    def often_long(every):
        def rule(candles):
            return int(candles[-1].close_ms // 3_600_000 % every != 0 or len(candles) < 5)
        return rule
    cases = [(series([0.0]), 1), (series([0.0] * 5), 0)]
    r = build(lab, rule=often_long, params={"every": 6}, market=market, cases=cases)
    assert "does not beat buy and hold per unit of risk" in r.failures


@pytest.mark.parametrize("kw,why", [
    ({"idea": "Z-9"}, "not registered"),
    ({"params": dict(a=1, b=1, c=1, d=1)}, "at most 3"),
    ({"params": {"drop": -1}}, "positive"),
    ({"cases": CASES[:1]}, "trap"),
    ({"market": MARKET[:300] + MARKET[301:]}, "evenly spaced"),
])
def test_refusals_test_nothing_and_log_nothing(lab, kw, why):
    with pytest.raises(Refused, match=why):
        build(lab, **kw)
    assert lab.rows() == []


@pytest.mark.parametrize("drop_line,why", [("- Killed by: no rebound\n", "Killed by"), ("- Source: test\n", "Source")])
def test_every_question_needs_an_answer(lab, drop_line, why):
    lab.hypotheses.write_text(lab.hypotheses.read_text().replace(drop_line, ""))
    with pytest.raises(Refused, match=why):
        build(lab)


def test_template_is_not_an_idea_and_committed_log_loads():
    with pytest.raises(Refused, match="not registered"):
        IdeaLab().regimes("ID-001")
    IdeaLab().winners()


def test_correlation_with_every_winner_is_mandatory(lab):
    build(lab)
    r = lab.holdout("A-1", buy_the_drop, MARKET, SPLIT, COSTS)
    with pytest.raises(Refused, match="A-1"):
        build(lab, "A-2")
    # A clone of the winner, compared on the build window, is rejected.
    clone = [buy_the_drop(0.012)(MARKET[max(0, t - 1):t + 1]) * (MARKET[t + 1].close / MARKET[t].close - 1)
             if t else 0.0 for t in range(len(MARKET) - 1)]
    r = build(lab, "A-2", approved={"A-1": clone})
    assert any("correlation" in f for f in r.failures)


def test_helpers():
    assert len(shifted_knobs({"a": 10, "b": 0.5, "c": 3})) == 27
    assert [k["a"] for k in shifted_knobs({"a": 10})] == [8, 10, 12]
    assert [k["a"] for k in shifted_knobs({"a": 1})] == [1, 2]
    cost = 2 * COSTS.rate()
    assert trade_returns([1, 1, 0, -1, 1], [.01, .02, .5, .01, .03], COSTS) == pytest.approx([.03 - cost, -.01 - cost, .03 - cost])
    s = trade_stats([.02, .04, -.01])
    assert (s.trades, s.win_p, s.payoff) == (3, pytest.approx(2 / 3), pytest.approx(3))
    assert trade_stats([.01]).payoff == 0
    pos = breakout_positions([1.0] * 50 + [2.0, 1.5, 0.5, 0.6])
    assert pos[49:] == [0, 1, 1, 0, 0]
