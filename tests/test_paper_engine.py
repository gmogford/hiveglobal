import csv
import json
import shutil

import pytest

from engine.brief import build_brief
from engine.paper_engine import EngineStateError, PaperEngine
from kernel.circuit_breaker import UTC_DAY_MS, State
from radar.regime_radar import Regime
from shadow.shadow_book import RoundTrip, ShadowBook
from validation import idea_lab
from validation.idea_lab import HISTORY, ROOT, Candle, IdeaLab, TradeStats, Winner, rule_sha

HOUR = 3_600_000
T0 = 20_000 * UTC_DAY_MS
START = T0 - HISTORY * HOUR


def follow(size):
    """Long after an up candle, short after a down candle, flat after an unchanged one."""
    def rule(candles):
        move = candles[-1].close - candles[-1].open
        return (move > size) - (move < -size)
    return rule


def broken(size):
    def rule(candles):
        raise KeyError("boom")
    return rule


def winner(idea="A", rule=follow, symbol="BTC", expectancy=0.004):
    return Winner(idea, symbol, (Regime.QUIET_TREND,), {"size": 0.1}, rule_sha(rule), TradeStats(100, 0.6, 2.0, expectancy))


def candle(i, move=0.0, symbol="BTC", px=100.0):
    """Candle i closes at T0 + i hours. The 2-wide range gives ATR 2, so stops sit 4 away."""
    return Candle(symbol, T0 + i * HOUR, px, px + 1, px - 1, px + move)


def make(d, rules=None, warm=True, **kw):
    rules = rules or {"A": follow}
    winners = {i: winner(i, r, **kw) for i, r in rules.items()}
    e = PaperEngine(winners, rules, ShadowBook(1.5, latency_ms=100), d, 10_000.0)
    if warm:
        ready(e)
    return e


def ready(e, symbol="BTC"):
    for i in range(-HISTORY + 1, 1):
        e.on_candle(candle(i, symbol=symbol))
    e.on_quote(symbol, 99.9, 100.1, T0)
    e.set_regime(symbol, Regime.QUIET_TREND, T0)


def enter(e, i=1):
    """Signal on candle i, then a print through our bid."""
    t = T0 + i * HOUR
    e.on_quote("BTC", 99.9, 100.1, t - 1)
    e.on_candle(candle(i, 0.5))
    e.on_trade("BTC", 99.8, 1e6, t + 200)
    return t


def log(e):
    p = e.dir / "risk.log"
    return p.read_text() if p.exists() else ""


# ------------------------------------------------------------ the loop
def test_signal_to_fill_to_signal_exit(tmp_path):
    e = make(tmp_path)
    t = enter(e)
    qty = e.book.position("A", "BTC")
    assert qty * (99.9 - e.plans["A"].stop_px) == pytest.approx(10_000 * 0.10 / 99.9 * 2 * 2, rel=0.03)  # 10% notional cap
    assert e.plans["A"].client_id == f"A:BTC:{t}"
    e.on_quote("BTC", 100.9, 101.1, t + 300)
    assert e.equity() > 10_000
    e.on_candle(candle(2, 0.0))
    assert e.book.position("A", "BTC") == 0 and not e.plans and len(e.book.round_trips) == 1
    rows = list(csv.DictReader((tmp_path / "paper_trades.csv").open()))
    assert [(r["side"], r["maker"]) for r in rows] == [("buy", "True"), ("sell", "False")]
    assert {r["client_id"] for r in rows} == {f"A:BTC:{t}"} and float(rows[1]["slippage_bps"]) > 0
    assert e.equity() - 10_000 == pytest.approx(e.book.round_trips[0].net_return * qty * 99.9)


def test_signal_flip_reverses_through_flat(tmp_path):
    e = make(tmp_path)
    enter(e)
    e.on_candle(candle(2, -0.5))
    assert e.book.position("A", "BTC") == 0 and e.plans["A"].side == "sell"


def test_protective_stop(tmp_path):
    e = make(tmp_path)
    t = enter(e)
    stop = e.plans["A"].stop_px
    e.on_trade("BTC", stop + 0.01, 1, t + 400)
    assert e.book.position("A", "BTC") > 0
    e.on_trade("BTC", stop - 0.5, 1, t + 500)
    assert e.book.position("A", "BTC") == 0 and e.book.round_trips[0].net_return < -0.04


def test_same_candle_twice_makes_one_order(tmp_path):
    e = make(tmp_path)
    e.on_candle(candle(1, 0.5))
    e.on_candle(candle(1, 0.5))
    assert len(e.book.orders) == 1


def test_unfilled_entry_is_replaced_next_candle(tmp_path):
    e = make(tmp_path)
    e.on_candle(candle(1, 0.5))
    e.on_candle(candle(2, 0.5))
    assert len(e.book.orders) == 1 and e.plans["A"].client_id.endswith(str(T0 + 2 * HOUR))
    e.on_candle(candle(3, 0.0))
    assert not e.book.orders and not e.plans


def test_open_candle_is_refused(tmp_path):
    with pytest.raises(ValueError, match="not closed"):
        make(tmp_path).on_candle(candle(1, 0.5), now_ms=T0 + 1)


# ------------------------------------------------------------ gates
def test_regime_gate_defaults_to_defensive(tmp_path):
    e = make(tmp_path)
    e.regime.clear()
    e.on_candle(candle(1, 0.5))
    assert not e.plans and "MACRO_EVENT_RISK" in log(e)
    e.set_regime("BTC", Regime.QUIET_TREND, T0 + HOUR)
    e.on_candle(candle(2, 0.5))
    assert e.plans
    for i in range(3, 8):
        e.on_candle(candle(i, 0.0))
    e.on_candle(candle(8, 0.5))                              # the reading is now 7 hours old
    assert not e.plans


def test_only_tested_rules_can_run(tmp_path):
    with pytest.raises(ValueError, match="has not passed"):
        PaperEngine({}, {"A": follow}, ShadowBook(1.5), tmp_path, 1000)
    with pytest.raises(ValueError, match="not the rule"):
        PaperEngine({"A": winner()}, {"A": broken}, ShadowBook(1.5), tmp_path, 1000)


def test_third_full_position_is_blocked_by_shared_limits(tmp_path):
    e = make(tmp_path, {i: follow for i in "ABCD"})
    e.on_candle(candle(1, 0.5))
    assert len(e.plans) == 3 and "limit 3" in log(e)          # the wall counts resting orders too
    assert sum(o.risk for o in e._open_risk()) <= 100 + 1e-6
    assert sum(o.notional for o in e._open_risk()) <= 3000 + 1e-6


def test_stop_flag_cancels_and_blocks_but_keeps_protection(tmp_path):
    e = make(tmp_path, {"A": follow, "B": follow})
    e.on_candle(candle(1, 0.5))
    e.on_trade("BTC", 99.8, e.plans["A"].qty, T0 + HOUR + 200)  # only A fills
    (tmp_path / "STOP.flag").touch()
    e.on_trade("BTC", 99.8, 1e6, T0 + HOUR + 300)
    assert not e.book.orders and e.book.position("B", "BTC") == 0 and e.book.position("A", "BTC") > 0
    e.on_trade("BTC", 90, 1, T0 + HOUR + 400)
    assert e.book.position("A", "BTC") == 0                    # the stop still worked
    e.on_quote("BTC", 99.9, 100.1, T0 + 2 * HOUR - 1)
    e.on_candle(candle(2, 0.5))
    assert not e.plans and "STOP.flag" in log(e)


def test_silent_feed_goes_orange_then_red_and_flattens(tmp_path):
    e = make(tmp_path)
    t = enter(e)
    assert e.heartbeat(t + 200 + 59_000).state is State.YELLOW
    assert e.heartbeat(t + 200 + 60_000).state is State.ORANGE
    assert e.book.position("A", "BTC") > 0
    v = e.heartbeat(t + 200 + 300_000)
    assert v.state is State.RED and e.book.position("A", "BTC") == 0
    assert (tmp_path / "LOCKED_BY_BREAKER").exists()


def test_another_market_cannot_hide_a_dead_feed(tmp_path):
    e = make(tmp_path)
    t = enter(e)
    assert e.on_quote("ETH", 9, 10, t + 100_000).state is State.ORANGE


def test_red_survives_an_engine_restart(tmp_path):
    e = make(tmp_path)
    t = enter(e)
    e.heartbeat(t + 400_000)
    e = make(tmp_path)
    e.on_candle(candle(1, 0.5))                              # replayed history, not acted on
    e.on_quote("BTC", 99.9, 100.1, t + HOUR - 1)
    e.on_candle(candle(2, 0.5))
    assert not e.plans and "breaker is RED" in log(e)


# ------------------------------------------------------------ faults
def test_crash_and_restart(tmp_path):
    e = make(tmp_path, {"A": follow, "B": follow})
    e.on_candle(candle(1, 0.5))
    e.on_trade("BTC", 99.8, e.plans["A"].qty, T0 + HOUR + 200)
    before = (e.book.to_dict(), dict(e.plans), e.equity())
    del e
    e = make(tmp_path, {"A": follow, "B": follow}, warm=False)
    e.on_quote("BTC", 99.9, 100.1, T0 + HOUR + 250)
    assert (e.book.to_dict(), e.plans, e.equity()) == (before[0], before[1], pytest.approx(before[2], abs=1))
    for i in range(-HISTORY + 1, 1):
        e.on_candle(candle(i))
    e.on_candle(candle(1, 0.5))                               # replayed: no second order
    assert len(e.book.orders) == 1 and e.book.to_dict() == before[0]
    e.on_trade("BTC", 90, 1e6, T0 + HOUR + 400)
    assert e.book.position("A", "BTC") == 0                   # restored stop works


def test_unusable_state_refuses_to_start(tmp_path):
    e = make(tmp_path)
    enter(e)
    with pytest.raises(EngineStateError, match="not loaded"):
        PaperEngine({"Z": winner("Z")}, {"Z": follow}, ShadowBook(1.5), tmp_path, 1000)
    e.state_path.write_text("{")
    with pytest.raises(EngineStateError):
        make(tmp_path)
    assert e.state_path.read_text() == "{"


def test_broken_rule_is_paused_and_others_continue(tmp_path):
    e = make(tmp_path, {"A": broken, "B": follow})
    e.on_candle(candle(1, 0.5))
    assert "KeyError" in e.paused["A"] and list(e.plans) == ["B"]


def test_missed_candle_stops_entries_until_history_is_refilled(tmp_path):
    e = make(tmp_path)
    e.on_quote("BTC", 99.9, 100.1, T0 + 3 * HOUR - 1)
    e.on_candle(candle(3, 0.5))
    assert not e.plans and "missed candles" in log(e)


# ------------------------------------------------------------ fade and streaks
def trips(n, ret, day=0):
    return [RoundTrip("A", "BTC", T0 + day * UTC_DAY_MS, ret)] * n


@pytest.mark.parametrize("n,ret,paused", [(20, 0.0019, True), (20, 0.0021, False), (19, -0.01, False)])
def test_fading_idea_pauses_after_twenty_trades(tmp_path, n, ret, paused):
    e = make(tmp_path)                                       # tested at 0.004 per trade
    e.book.round_trips = trips(n, ret)
    e._check_fade("A")
    assert ("A" in e.paused) is paused
    if paused:
        e._save()
        e = make(tmp_path)                                   # the pause survives a restart
        e.on_candle(candle(1, 0.5))
        assert not e.plans and "paused" in log(e)
        e.resume("A")
        e._check_fade("A")
        assert not e.paused


def test_losing_streak_resets_each_day_so_the_desk_can_recover(tmp_path):
    e = make(tmp_path)
    e.book.round_trips = trips(5, -0.0001)
    assert e.on_quote("BTC", 99.9, 100.1, T0 + 10).state is State.ORANGE
    t = T0 + UTC_DAY_MS
    e.on_quote("BTC", 99.9, 100.1, t)
    e.on_quote("BTC", 99.9, 100.1, t + HOUR)
    assert e.on_quote("BTC", 99.9, 100.1, t + 2 * HOUR).state is State.GREEN


# ------------------------------------------------------------ brief
def test_brief(tmp_path):
    for d in ("ideas", "reports"):
        shutil.copytree(ROOT / d, tmp_path / d)
    lab, desk = IdeaLab(tmp_path), tmp_path / "desk"
    lab.trials.write_text(",".join(idea_lab.COLUMNS) + "\n")
    desk.mkdir()
    assert "Nothing needs you" in build_brief(lab, desk, T0)
    e = make(desk)
    t = enter(e)
    e.heartbeat(t + 400_000)
    e.paused = {i: "faded" for i in "XYZ"}
    e._save()
    (desk / "STOP.flag").touch()
    text = build_brief(lab, desk, t + 400_000)
    assert "Breaker: RED" in text and "data_age" in text and "- A: 1 trades" in text
    assert "3. Keep X paused" in text and "4. " not in text and "2 more not shown" in text
    assert json.loads(e.state_path.read_text())["paused"]     # the brief changed nothing
