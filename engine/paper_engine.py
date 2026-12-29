"""Paper engine: joins the three loops. No model call and no exchange connection in this file.

    closed candle -> rule -> regime gate (radar) -> risk wall -> resting shadow order
    quote / trade -> fills, protective stops -> breaker

The caller supplies public market data through on_quote, on_trade and on_candle, and calls
heartbeat() on a timer so that a silent feed is noticed. Only holdout winners can run, using the
exact rule and knobs that were tested.
"""
from __future__ import annotations

import csv
import json
import math
import os
from collections import deque
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from statistics import fmean

from kernel.circuit_breaker import UTC_DAY_MS, CircuitBreaker, Reading, Verdict
from radar.regime_radar import Regime
from risk.risk_wall import OpenRisk, Signal, atr, check_entry, stop_requested
from shadow.shadow_book import ShadowBook, ShadowFill
from validation.idea_lab import HISTORY, Candle, MakeRule, Winner, rule_sha, run_rule

STATE_VERSION = 1
FADE_TRADES = 20
REGIME_MAX_AGE_MS = 5 * 3_600_000
FILL_COLUMNS = ("ts_ms", "client_id", "idea_id", "symbol", "side", "px", "qty", "fee", "maker", "bid", "ask",
                "slippage_bps")


class EngineStateError(RuntimeError):
    """Saved state exists but cannot be used. It is never replaced by a fresh book."""


@dataclass
class Plan:
    """An entry order and the position it becomes. Counts against the limits until flat."""
    client_id: str
    order_id: int
    side: str
    qty: float
    limit_px: float
    stop_px: float


class PaperEngine:
    def __init__(self, winners: Mapping[str, Winner], rules: Mapping[str, MakeRule], book: ShadowBook,
                 state_dir: str | Path, start_equity: float) -> None:
        if not 0 < start_equity < math.inf:
            raise ValueError("start_equity must be positive")
        self.winners, self.rules = {}, {}
        for idea_id, make_rule in rules.items():
            if idea_id not in winners:
                raise ValueError(f"{idea_id} has not passed the holdout")
            if rule_sha(make_rule) != winners[idea_id].rule_sha:
                raise ValueError(f"{idea_id}: this is not the rule that was tested")
            self.winners[idea_id] = winners[idea_id]
            self.rules[idea_id] = make_rule(**winners[idea_id].params)
        self.dir = Path(state_dir)
        self.breaker = CircuitBreaker(self.dir)
        self.book = book
        self.start_equity = start_equity
        self.state_path = self.dir / "engine_state.json"
        self.plans: dict[str, Plan] = {}
        self.paused: dict[str, str] = {}
        self.last_candle: dict[str, int] = {}       # newest candle acted on, per symbol
        self.fade_from: dict[str, int] = {}         # round trips the fade check skips, set by resume()
        self.history: dict[str, deque[Candle]] = {}
        self.regime: dict[str, tuple[Regime, int]] = {}
        self._seen: dict[str, int] = {}             # time of the newest data, per symbol
        self._started: int | None = None
        self._load()

    # ------------------------------------------------------------ inputs
    def set_regime(self, symbol: str, regime: Regime, ts_ms: int) -> None:
        self.regime[symbol] = (Regime(regime), ts_ms)

    def on_quote(self, symbol: str, bid: float, ask: float, ts_ms: int, now_ms: int | None = None) -> Verdict:
        self.book.on_quote(symbol, bid, ask)
        self._saw(symbol, ts_ms)
        return self._guard(now_ms or ts_ms)

    def on_trade(self, symbol: str, px: float, qty: float, ts_ms: int, now_ms: int | None = None) -> Verdict:
        self._saw(symbol, ts_ms)
        if stop_requested(self.dir):
            self._cancel_entries()  # before matching, so that a stopped desk cannot gain exposure
        for fill in self.book.on_trade(symbol, px, qty, ts_ms):
            self._record(fill)
        for idea_id, plan in list(self.plans.items()):
            if self.winners[idea_id].symbol == symbol and self.book.position(idea_id, symbol):
                if (px <= plan.stop_px) if plan.side == "buy" else (px >= plan.stop_px):
                    self._close(idea_id, ts_ms)
        return self._guard(now_ms or ts_ms)

    def heartbeat(self, now_ms: int) -> Verdict:
        return self._guard(now_ms)

    def on_candle(self, c: Candle, now_ms: int | None = None) -> None:
        """Closed candles only. Replaying past candles after a restart refills history without trading."""
        now_ms = now_ms or c.close_ms
        if c.close_ms > now_ms:
            raise ValueError("candle has not closed")
        past = self.history.setdefault(c.symbol, deque(maxlen=HISTORY))
        if past and c.close_ms <= past[-1].close_ms:
            return
        if len(past) >= 2 and c.close_ms - past[-1].close_ms != past[-1].close_ms - past[-2].close_ms:
            self._note(now_ms, c.symbol, ["missed candles: history cleared, replay it before entries resume"])
            past.clear()
        past.append(c)
        if c.close_ms <= self.last_candle.get(c.symbol, -1):
            return
        self.last_candle[c.symbol] = c.close_ms
        self._saw(c.symbol, c.close_ms)
        verdict = self._guard(now_ms)
        for idea_id, w in self.winners.items():
            if w.symbol == c.symbol:
                self._decide(idea_id, w, past, verdict, c.close_ms, now_ms)
        self._save()

    def resume(self, idea_id: str) -> None:
        """A human decision: restart a paused idea with a fresh 20-trade window."""
        del self.paused[idea_id]
        self.fade_from[idea_id] = sum(t.pod == idea_id for t in self.book.round_trips)
        self._save()

    def equity(self) -> float:
        return self.start_equity + self.book.net_value()

    # ------------------------------------------------------------ decisions
    def _decide(self, idea_id: str, w: Winner, past: deque, verdict: Verdict, candle_ms: int, now_ms: int) -> None:
        plan = self.plans.get(idea_id)
        if plan and self.book.cancel(plan.order_id):  # an entry rests for one candle at most
            self._settle(idea_id)
        if len(past) < HISTORY:
            return  # an open position keeps its stop
        try:
            want = run_rule(self.rules[idea_id], past)
        except Exception as e:  # one broken rule must not take down the others, or the stops
            self.paused[idea_id] = f"rule failed: {type(e).__name__}: {e}"
            want = 0
        if want * self.book.position(idea_id, w.symbol) <= 0 and idea_id in self.plans:
            self._close(idea_id, now_ms)
        if not want or idea_id in self.plans:
            return

        client_id = f"{idea_id}:{w.symbol}:{candle_ms}"  # one per idea, market and candle: retries cannot duplicate
        regime, at = self.regime.get(w.symbol, (Regime.MACRO_EVENT_RISK, now_ms))
        if now_ms - at > REGIME_MAX_AGE_MS:
            regime = Regime.MACRO_EVENT_RISK
        quote = self.book.quote(w.symbol)
        if idea_id in self.paused:
            return self._note(now_ms, client_id, [f"paused: {self.paused[idea_id]}"])
        if regime not in w.regimes:
            return self._note(now_ms, client_id, [f"regime {regime.value} is not one this idea was registered for"])
        if quote is None:
            return self._note(now_ms, client_id, ["no valid quote"])

        side, px = ("buy", quote[0]) if want > 0 else ("sell", quote[1])
        decision = check_entry(Signal(idea_id, w.symbol, side, px, atr(past), w.stats.win_p, w.stats.payoff),
                               self.equity(), self._open_risk(), verdict, stop_requested(self.dir))
        if not decision.approved:
            return self._note(now_ms, client_id, list(decision.reasons))
        order_id = self.book.place(idea_id, w.symbol, side, px, decision.qty, now_ms)
        self.plans[idea_id] = Plan(client_id, order_id, side, decision.qty, px, decision.stop_px)

    def _open_risk(self) -> list[OpenRisk]:
        return [OpenRisk(i, self.winners[i].symbol, p.qty * p.limit_px, p.qty * abs(p.limit_px - p.stop_px))
                for i, p in self.plans.items()]

    def _saw(self, symbol: str, ts_ms: int) -> None:
        self._seen[symbol] = max(ts_ms, self._seen.get(symbol, 0))

    def _guard(self, now_ms: int) -> Verdict:
        """Runs on every event: the breaker, STOP.flag, then what they require."""
        if self._started is None:
            self._started = now_ms
        # The age that matters is that of the stalest market we have exposure in.
        exposed = {self.winners[i].symbol for i in self.plans}
        newest = max(self._seen.values(), default=self._started)
        needed = min((self._seen.get(s, self._started) for s in exposed), default=newest)
        verdict = self.breaker.evaluate(Reading(now_ms, self.equity(), self._losing_streak(now_ms),
                                                max(0.0, (now_ms - needed) / 1000)))
        if verdict.must_flatten:
            for idea_id in list(self.plans):
                self._close(idea_id, now_ms)
        elif stop_requested(self.dir) or not verdict.allow_new_risk:
            self._cancel_entries()
        return verdict

    def _losing_streak(self, now_ms: int) -> int:
        """Losses in a row today (UTC). Without the daily reset, ORANGE would block the very trades
        that could end the streak, and the desk could never recover."""
        n = 0
        for t in reversed(self.book.round_trips):
            if t.net_return >= 0 or t.closed_ms // UTC_DAY_MS != now_ms // UTC_DAY_MS:
                break
            n += 1
        return n

    def _check_fade(self, idea_id: str) -> None:
        mine = [t.net_return for t in self.book.round_trips if t.pod == idea_id][self.fade_from.get(idea_id, 0):]
        if len(mine) < FADE_TRADES or idea_id in self.paused:
            return
        recent, tested = fmean(mine[-FADE_TRADES:]), self.winners[idea_id].stats.expectancy
        if recent < max(0.0, tested / 2):
            self.paused[idea_id] = (f"last {FADE_TRADES} trades averaged {recent * 1e4:+.1f} bps, "
                                    f"tested at {tested * 1e4:+.1f}")

    # ------------------------------------------------------------ orders and records
    def _cancel_entries(self) -> None:
        cancelled = [i for i, p in self.plans.items() if self.book.cancel(p.order_id)]
        for idea_id in cancelled:
            self._settle(idea_id)
        if cancelled:
            self._save()

    def _close(self, idea_id: str, ts_ms: int) -> None:
        """Cancel what rests and cross the spread to get flat."""
        self.book.cancel(self.plans[idea_id].order_id)
        fill = self.book.close_at_market(idea_id, self.winners[idea_id].symbol, ts_ms)
        if fill:
            self._record(fill)
        else:
            self._settle(idea_id)
            self._save()

    def _settle(self, idea_id: str) -> None:
        """Bring a plan in line with the book: drop it once flat with nothing resting."""
        plan = self.plans[idea_id]
        if plan.order_id in self.book.orders:
            return
        held = abs(self.book.position(idea_id, self.winners[idea_id].symbol))
        if held:
            plan.qty = held
        else:
            del self.plans[idea_id]

    def _record(self, f: ShadowFill) -> None:
        client_id = self.plans[f.pod].client_id
        self._settle(f.pod)
        self._check_fade(f.pod)
        self._save()  # state first: after a crash the CSV may lack a row, but the book is right
        quote = self.book.quote(f.symbol)
        worse = ""
        if quote:
            worse = round((f.px / (sum(quote) / 2) - 1) * 1e4 * (1 if f.side == "buy" else -1), 3)
        path = self.dir / "paper_trades.csv"
        new = not path.exists()
        with path.open("a", newline="") as fh:
            out = csv.writer(fh)
            if new:
                out.writerow(FILL_COLUMNS)
            out.writerow([f.ts_ms, client_id, f.pod, f.symbol, f.side, f.px, f.qty, f.fee, f.maker,
                          *(quote or ("", "")), worse])

    def _note(self, ts_ms: int, subject: str, reasons: list[str]) -> None:
        with (self.dir / "risk.log").open("a") as fh:
            fh.write(json.dumps({"ts_ms": ts_ms, "subject": subject, "reasons": reasons}) + "\n")

    # ------------------------------------------------------------ persistence
    def _save(self) -> None:
        state = {"version": STATE_VERSION, "start_equity": self.start_equity, "equity": self.equity(),
                 "book": self.book.to_dict(), "plans": {k: asdict(p) for k, p in self.plans.items()},
                 "paused": self.paused, "last_candle": self.last_candle, "fade_from": self.fade_from}
        tmp = self.state_path.with_suffix(".tmp")
        with tmp.open("w") as fh:
            json.dump(state, fh, sort_keys=True, allow_nan=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.state_path)  # atomic: a crash leaves the old file or the new one

    def _load(self) -> None:
        if not self.state_path.exists():
            self._save()
            return
        try:
            d = json.loads(self.state_path.read_text())
            if d["version"] != STATE_VERSION:
                raise ValueError(f"version {d['version']}")
            self.start_equity = float(d["start_equity"])
            self.book.restore(d["book"])
            self.plans = {k: Plan(**p) for k, p in d["plans"].items()}
            self.paused, self.last_candle = dict(d["paused"]), dict(d["last_candle"])
            self.fade_from = dict(d["fade_from"])
        except (ValueError, KeyError, TypeError) as e:
            raise EngineStateError(f"{self.state_path} is unusable ({type(e).__name__}: {e})") from e
        orphans = sorted(set(self.plans) - set(self.winners))
        if orphans:
            raise EngineStateError(f"open positions or orders belong to ideas that are not loaded: {orphans}")
