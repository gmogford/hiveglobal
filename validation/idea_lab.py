"""Idea lab: takes one registered idea through every gate, once.

BUILD    first 65% of history: example cases, purged walk-forward, 2x costs with a one-bar delay,
         every knob moved -20% / 0 / +20%, and two baselines.
HOLDOUT  last 35%: opened once per idea, with the knobs, rule source and data frozen at BUILD.

One failed gate buries the idea. Every attempt goes to reports/trials.csv. The rule receives only the
candles up to the current bar, and the paper engine runs the same function, so what trades is what
was tested. Exception: the engine also holds a protective stop, which is not modelled here.
"""
from __future__ import annotations

import csv
import hashlib
import inspect
import itertools
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import fmean, pstdev

from radar.regime_radar import Regime
from validation.walk_forward import Costs, PurgedWalkForward, SleeveReport, net_returns, validate_sleeve

ROOT = Path(__file__).resolve().parent.parent
BUILD_FRACTION = 0.65
HISTORY = 200            # candles a rule sees, here and in the engine
MAX_KNOBS = 3
KNOB_SHIFT = 0.20
BREAKOUT_BARS = 50
MIN_TRADES = 30
QUESTIONS = ("Edge", "Regime", "Killed by", "Not a repeat", "Source")
COLUMNS = ("time_utc", "idea_id", "stage", "passed", "symbol", "regimes", "params", "rule_sha", "data_sha",
           "stats", "failures")


@dataclass(frozen=True)
class Candle:
    symbol: str
    close_ms: int
    open: float
    high: float
    low: float
    close: float

    def __post_init__(self) -> None:
        if not (0 < self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high < math.inf):
            raise ValueError(f"inconsistent candle: {self}")


Rule = Callable[[Sequence[Candle]], int]     # last HISTORY closed candles -> -1, 0 or 1
MakeRule = Callable[..., Rule]               # knobs as keyword arguments -> rule
Case = tuple[Sequence[Candle], int]          # candles, position the rule should take


@dataclass(frozen=True)
class TradeStats:
    trades: int
    win_p: float
    payoff: float       # mean win / mean loss
    expectancy: float   # mean net return per trade, base costs


@dataclass(frozen=True)
class Winner:
    idea_id: str
    symbol: str
    regimes: tuple[Regime, ...]
    params: dict
    rule_sha: str
    stats: TradeStats


@dataclass(frozen=True)
class Result:
    passed: bool
    failures: tuple[str, ...]
    stats: TradeStats
    report: SleeveReport | None
    ideas_tested_before: int   # the more ideas tried, the likelier that a pass is luck


class Refused(ValueError):
    """The run is not allowed. Nothing was tested and nothing was logged."""


def rule_sha(make_rule: MakeRule) -> str:
    """Covers the source of make_rule itself, not helpers it calls: keep a rule self-contained."""
    return hashlib.sha256(inspect.getsource(make_rule).encode()).hexdigest()[:16]


def _data_sha(candles: Sequence[Candle]) -> str:
    return hashlib.sha256(json.dumps([list(asdict(c).values()) for c in candles]).encode()).hexdigest()[:16]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def run_rule(rule: Rule, history: Sequence[Candle]) -> int:
    pos = rule(tuple(history))
    if isinstance(pos, bool) or pos not in (-1, 0, 1):
        raise ValueError(f"a rule must return -1, 0 or 1, got {pos!r}")
    return int(pos)


def shifted_knobs(params: Mapping[str, float]) -> list[dict]:
    """Every combination of each knob at -20%, 0 and +20%. Whole-number knobs move by at least 1."""
    choices = []
    for v in params.values():
        if isinstance(v, int):
            step = max(1, round(v * KNOB_SHIFT))
            choices.append([x for x in (v - step, v, v + step) if x >= 1])
        else:
            choices.append([v * (1 - KNOB_SHIFT), v, v * (1 + KNOB_SHIFT)])
    return [dict(zip(params, combo)) for combo in itertools.product(*choices)]


def trade_returns(positions: Sequence[float], returns: Sequence[float], costs: Costs) -> list[float]:
    """Net return of each trade: one unbroken run of the same position, paying costs in and out."""
    out: list[float] = []
    held = 0.0
    for pos, ret in zip(positions, returns):
        if pos and pos != held:
            out.append(-2 * costs.rate())
        if pos:
            out[-1] += pos * ret
        held = pos
    return out


def trade_stats(trades: Sequence[float]) -> TradeStats:
    """With no losing trade the payoff is unknown, so it is 0 and the risk wall sizes to nothing."""
    if not trades:
        return TradeStats(0, 0.0, 0.0, 0.0)
    wins, losses = [t for t in trades if t > 0], [-t for t in trades if t < 0]
    payoff = fmean(wins) / fmean(losses) if wins and losses else 0.0
    return TradeStats(len(trades), len(wins) / len(trades), payoff, fmean(trades))


def _score(returns: Sequence[float]) -> float:
    """Return per unit of risk. Raw return would mostly compare time spent in the market."""
    sd = pstdev(returns)
    return fmean(returns) / sd if sd > 0 else 0.0


def breakout_positions(closes: Sequence[float]) -> list[float]:
    """Long after a 50-bar high, flat after a 50-bar low."""
    out, pos = [], 0.0
    for i, c in enumerate(closes):
        past = closes[max(0, i - BREAKOUT_BARS):i]
        if len(past) == BREAKOUT_BARS:
            pos = 1.0 if c > max(past) else 0.0 if c < min(past) else pos
        out.append(pos)
    return out


class IdeaLab:
    def __init__(self, root: Path = ROOT) -> None:
        self.hypotheses = root / "ideas" / "hypotheses.md"
        self.graveyard = root / "ideas" / "graveyard.md"
        self.trials = root / "reports" / "trials.csv"

    # ------------------------------------------------------------ records
    def rows(self) -> list[dict]:
        with self.trials.open(newline="") as fh:
            reader = csv.DictReader(fh)
            if tuple(reader.fieldnames or ()) != COLUMNS:
                raise ValueError("trials.csv has unexpected columns")
            return list(reader)

    def _log(self, row: dict) -> None:
        with self.trials.open("a", newline="") as fh:
            csv.DictWriter(fh, COLUMNS).writerow({**row, "time_utc": _now().isoformat(timespec="seconds")})

    def _buried(self) -> set[str]:
        return set(re.findall(r"^- \*\*(\S+)\*\*", self.graveyard.read_text(), re.M))

    def bury(self, idea_id: str, reason: str) -> None:
        with self.graveyard.open("a") as fh:
            fh.write(f"- **{idea_id}** ({_now():%Y-%m-%d}): {reason}\n")

    def regimes(self, idea_id: str) -> tuple[Regime, ...]:
        """Check that the idea is registered with every question answered. Returns its regimes."""
        m = re.search(rf"^## {re.escape(idea_id)}[ \t]*\n(.*?)(?=^## |\Z)", self.hypotheses.read_text(), re.M | re.S)
        if not m:
            raise Refused(f"{idea_id} is not registered in {self.hypotheses.name}")
        answers = dict(re.findall(r"^- ([^:\n]+):[ \t]*(\S.*)$", m[1], re.M))
        missing = [q for q in QUESTIONS if q not in answers]
        if missing:
            raise Refused(f"{idea_id} has no answer for: {', '.join(missing)}")
        try:
            return tuple(Regime(x.strip()) for x in answers["Regime"].split(","))
        except ValueError as e:
            raise Refused(f"{idea_id}: {e}") from e

    def winners(self) -> dict[str, Winner]:
        """Ideas that passed the holdout and have not been buried since."""
        buried = self._buried()
        return {r["idea_id"]: Winner(r["idea_id"], r["symbol"], tuple(Regime(x) for x in r["regimes"].split()),
                                     json.loads(r["params"]), r["rule_sha"], TradeStats(**json.loads(r["stats"])))
                for r in self.rows()
                if r["stage"] == "HOLDOUT" and r["passed"] == "True" and r["idea_id"] not in buried}

    # ------------------------------------------------------------ stages
    def build(self, idea_id: str, make_rule: MakeRule, params: dict, candles: Sequence[Candle],
              splitter: PurgedWalkForward, costs: Costs, cases: Sequence[Case],
              approved: Mapping[str, Sequence[float]] | None = None) -> Result:
        """`cases` needs at least one good entry and one look-alike trap (expected position 0).

        `approved` holds, for every current winner, its net return per bar on these candles.
        """
        regimes = self.regimes(idea_id)
        if idea_id in self._buried() or any(r["idea_id"] == idea_id for r in self.rows()):
            raise Refused(f"{idea_id} has been tested already; a variant is a new idea with a new ID")
        if len(params) > MAX_KNOBS:
            raise Refused(f"{len(params)} knobs, at most {MAX_KNOBS} allowed")
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v < math.inf for v in params.values()):
            raise Refused("knobs must be positive numbers")
        if not any(want for _, want in cases) or all(want for _, want in cases):
            raise Refused("cases need at least one entry and at least one trap")
        returns, approved = self._prepare(candles, approved)
        # The last build return would end on the first holdout price, so it is dropped.
        end = self._cut(returns) - 1
        rule = make_rule(**params)
        missed = [i for i, (seen, want) in enumerate(cases) if run_rule(rule, seen) != want]
        if missed:
            result = self._result([f"example case {i} handled wrongly" for i in missed], trade_stats([]), None)
        else:
            result = self._gates(make_rule, params, candles, returns[:end], splitter, costs,
                                 {k: v[:end] for k, v in approved.items()}, neighbours=True)
        self._finish(result, {
            "idea_id": idea_id, "stage": "BUILD", "symbol": candles[0].symbol,
            "regimes": " ".join(r.value for r in regimes), "params": json.dumps(params, sort_keys=True),
            "rule_sha": rule_sha(make_rule), "data_sha": _data_sha(candles)})
        return result

    def holdout(self, idea_id: str, make_rule: MakeRule, candles: Sequence[Candle], splitter: PurgedWalkForward,
                costs: Costs, approved: Mapping[str, Sequence[float]] | None = None) -> Result:
        """Open the sealed 35%. The opening is logged first, so a crash still spends it."""
        rows = [r for r in self.rows() if r["idea_id"] == idea_id]
        if [(r["stage"], r["passed"]) for r in rows] != [("BUILD", "True")] or idea_id in self._buried():
            raise Refused(f"{idea_id} needs one passed BUILD and an unopened holdout")
        row = rows[0]
        if row["rule_sha"] != rule_sha(make_rule) or row["data_sha"] != _data_sha(candles):
            raise Refused("the rule or the data changed since BUILD")
        returns, approved = self._prepare(candles, approved)
        self._log({**row, "stage": "HOLDOUT_OPENED", "passed": "", "stats": "", "failures": ""})
        single = PurgedWalkForward(1, len(returns) - self._cut(returns), splitter.embargo, splitter.label_horizon)
        result = self._gates(make_rule, json.loads(row["params"]), candles, returns, single, costs, approved,
                             neighbours=False)
        self._finish(result, {**row, "stage": "HOLDOUT"})
        return result

    # ------------------------------------------------------------ internals
    @staticmethod
    def _cut(returns: Sequence[float]) -> int:
        return math.floor(len(returns) * BUILD_FRACTION)

    def _prepare(self, candles, approved) -> tuple[list[float], dict[str, Sequence[float]]]:
        steps = {b.close_ms - a.close_ms for a, b in zip(candles, candles[1:])}
        if len(steps) != 1 or min(steps) <= 0 or len({c.symbol for c in candles}) != 1:
            raise Refused("candles must be one symbol, in order, evenly spaced, without gaps")
        returns = [b.close / a.close - 1 for a, b in zip(candles, candles[1:])]
        approved = dict(approved or {})
        absent = set(self.winners()) - set(approved)
        if absent or any(len(s) != len(returns) for s in approved.values()):
            raise Refused(f"the correlation gate needs returns on these bars for every winner; missing {sorted(absent)}")
        return returns, approved

    def _result(self, failures: list[str], stats: TradeStats, report: SleeveReport | None) -> Result:
        return Result(not failures, tuple(failures), stats, report, len({r["idea_id"] for r in self.rows()}))

    def _finish(self, result: Result, row: dict) -> None:
        reasons = "; ".join(result.failures)
        self._log({**row, "passed": str(result.passed), "stats": json.dumps(asdict(result.stats)), "failures": reasons})
        if not result.passed:
            self.bury(row["idea_id"], f"{row['stage']}: {reasons}")

    def _gates(self, make_rule, params, candles, returns, splitter, costs, approved, neighbours) -> Result:
        def evaluate(knobs: dict, delay: bool = False) -> tuple[SleeveReport, list[float]]:
            rule, trades = make_rule(**knobs), []

            def sleeve(train, test):
                pos = [float(run_rule(rule, candles[t + 1 - HISTORY:t + 1])) if t + 1 >= HISTORY else 0.0 for t in test]
                if delay:
                    pos = [0.0, *pos[:-1]]
                trades.extend(trade_returns(pos, [returns[t] for t in test], costs))
                return pos
            return validate_sleeve(sleeve, returns, splitter, costs, approved), trades

        report, trades = evaluate(params)
        failures, stats = list(report.failures), trade_stats(trades)
        if stats.trades < MIN_TRADES:
            failures.append(f"only {stats.trades} out-of-sample trades, need {MIN_TRADES}")
        if not evaluate(params, delay=True)[0].stressed_expectancy > 0:
            failures.append("not profitable one bar late at 2x costs")
        if neighbours:
            weak = [k for k in shifted_knobs(params) if k != params and not evaluate(k)[0].expectancy > 0]
            if weak:
                failures.append(f"loses money with knobs moved 20%, e.g. {weak[0]} ({len(weak)} in all)")

        idx = report.oos_index
        breakout = breakout_positions([c.close for c in candles[:len(returns)]])
        for name, pos in (("buy and hold", [1.0] * len(idx)), ("50-bar breakout", [breakout[i] for i in idx])):
            if not _score(report.oos_returns) > _score(net_returns(pos, [returns[i] for i in idx], costs)):
                failures.append(f"does not beat {name} per unit of risk")
        return self._result(failures, stats, report)
