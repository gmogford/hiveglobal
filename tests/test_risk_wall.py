import json
import math
from pathlib import Path
from types import SimpleNamespace as C

import pytest

from kernel.circuit_breaker import State, Verdict
from risk import risk_wall as rw
from risk.risk_wall import OpenRisk, Signal, atr, check_entry, stop_requested

GREEN = Verdict(State.GREEN, ())


def sig(price=100.0, a=5.0, side="buy", win_p=0.6, payoff=2.0, idea="x", symbol="BTC"):
    return Signal(idea, symbol, side, price, a, win_p, payoff)


def check(s=None, equity=10_000.0, open_risk=(), verdict=GREEN, stopped=False):
    return check_entry(s or sig(), equity, open_risk, verdict, stopped)


def test_half_percent_risk_from_a_two_atr_stop():
    d = check()
    assert d.approved and d.stop_px == 90
    assert d.qty * (100 - d.stop_px) == pytest.approx(50)     # 0.5% of 10,000
    assert check(sig(side="sell")).stop_px == 110


def test_position_cap_binds_when_the_stop_is_tight():
    assert check(sig(a=0.5)).qty * 100 == pytest.approx(1000)  # 10% of equity, not 50%


def test_quarter_kelly_binds_when_the_edge_is_thin():
    d = check(sig(win_p=0.505, payoff=1.0))                    # Kelly 1%, a quarter of it is 0.25%
    assert d.qty * 10 == pytest.approx(25)


def test_yellow_halves_every_cap():
    for s in (sig(), sig(a=0.5), sig(win_p=0.505, payoff=1.0)):
        assert check(s, verdict=Verdict(State.YELLOW, ())).qty == pytest.approx(check(s).qty / 2)


def test_cluster_risk_is_shared_across_crypto():
    held = [OpenRisk("y", "ETH", 700, 70)]                     # 0.7% used, 0.3% left
    assert check(open_risk=held).qty * 10 == pytest.approx(30)


def test_gross_exposure_is_shared():
    held = [OpenRisk("y", "ETH", 2600, 1)]                     # 26% used, 4% left
    assert check(sig(a=0.5), open_risk=held).qty * 100 == pytest.approx(400)


@pytest.mark.parametrize("kw,why", [
    (dict(stopped=True), "STOP.flag"),
    (dict(verdict=Verdict(State.ORANGE, ())), "ORANGE"),
    (dict(verdict=Verdict(State.RED, ())), "RED"),
    (dict(open_risk=[OpenRisk(str(i), "BTC", 1, 1) for i in range(3)]), "limit 3"),
    (dict(open_risk=[OpenRisk("x", "BTC", 1, 1)]), "already has"),
    (dict(open_risk=[OpenRisk("y", "ETH", 1, 100)]), "cluster"),
    (dict(open_risk=[OpenRisk("y", "ETH", 3000, 1)]), "gross"),
    (dict(s=sig(a=50.0)), "no valid stop"),
    (dict(s=sig(a=60.0, side="sell")), "no valid stop"),
    (dict(s=sig(win_p=0.3, payoff=1.0)), "Kelly"),
    (dict(s=sig(payoff=0.0)), "Kelly"),
    (dict(s=sig(a=math.nan)), "bad data"),
    (dict(s=sig(a=0.0)), "bad data"),
    (dict(s=sig(price=math.inf)), "bad data"),
    (dict(s=sig(side="long")), "bad data"),
    (dict(equity=0.0), "bad data"),
])
def test_every_limit_blocks_a_bad_order(kw, why):
    d = check(**kw)
    assert not d.approved and d.qty == 0 and why in " ".join(d.reasons)


def test_limits_match_the_existing_bot():
    cfg = json.loads((Path(__file__).parent.parent / "config" / "limits.json").read_text())["risk"]
    assert (rw.RISK_PER_TRADE, rw.MAX_POSITION_FRAC, rw.MAX_GROSS_FRAC) == (
        cfg["max_risk_per_trade"], cfg["max_position_frac"], cfg["max_gross_frac"])


def test_atr():
    bars = [C(high=11, low=9, close=10)] * 15
    assert atr(bars) == 2 and math.isnan(atr(bars[:14]))
    assert atr([*bars, C(high=15, low=14, close=14)]) == pytest.approx((13 * 2 + 5) / 14)  # the gap counts


def test_stop_flag(tmp_path):
    assert not stop_requested(tmp_path)
    (tmp_path / "STOP.flag").symlink_to("/nonexistent")
    assert stop_requested(tmp_path)
    (tmp_path / "file").write_text("")
    assert stop_requested(tmp_path / "file")                   # cannot tell, so stopped
