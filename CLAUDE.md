# Desk constitution

Three loops: **Radar** (Claude classifies the regime) -> **Shadow** (paper maker book, pod allocation)
-> **Kernel** (deterministic circuit breaker). `engine/paper_engine.py` joins them. Models advise; code
decides size, limits and orders.

## Articles

1. **No model places live orders.** Opus, and every other model or agent, never submits, amends or
   cancels a live order, directly or through a script it runs. The desk is paper only. There is no
   exchange connector in this repo and `hive_trader`'s `LiveVenue` raises. Adding one needs an explicit
   human request, after the full test suite passes.
2. **Validation is purged walk-forward.** Every sleeve goes through `validation/walk_forward.py`: labels
   purged, embargo of at least 1 bar (no default, 0 is an error), positive expectancy at 2x fees and
   slippage, correlation below 0.35 with every approved sleeve. No shuffled or in-sample results as
   evidence.
3. **Size is at most 0.25x Kelly.**
4. **Loss at the stop is at most 1% of equity per trade.** Articles 3 and 4 are enforced by
   `capped_position_fraction()`. These are ceilings: where another limit is tighter, it wins.
   `risk/risk_wall.py` currently allows 0.5% per trade, 1% across markets that move together, 3
   positions, 10% notional per position and 30% in total.
5. **The breaker outranks everything.** ORANGE: no new risk. RED: flatten and lock.
6. **One idea, one trial.** An idea is registered in `ideas/hypotheses.md` before it is tested, has at most
   3 knobs, and gets one BUILD run on the first 65% of history and one look at the sealed last 35%, both
   through `validation/idea_lab.py`. One failed gate sends it to `ideas/graveyard.md`. Do not retune it,
   rename it to try again, or look at the sealed data by another route.

## Before any strategy code

Answer these in `ideas/hypotheses.md`. A vague answer means the idea is rejected.

1. What inefficiency creates the edge, and who keeps losing on the other side?
2. Which regime does it fit?
3. What is the cheapest test that would kill it?
4. Why is it not already in the graveyard?

Every number needs a source and a UTC time. Missing data means skip, never guess. Hand work over in one
line: `IDEA | REGIME | FILE | CHECK | STATUS`.

## Humans only

- Edit `kernel/circuit_breaker.py` or `risk/risk_wall.py`.
- Delete `runtime/desk/LOCKED_BY_BREAKER`. After that and a restart, drawdown is measured from the equity
  at that point, so review the loss first.
- Create or remove `runtime/desk/STOP.flag`. It cancels resting entries and blocks new ones; open
  positions keep their stops.
- Open an idea's holdout, resume a paused idea, or apply anything the brief suggests.
- Read `.env.live`.

`scripts/guard_sandbox.py` blocks agents from the files above on every tool call. If it blocks you, stop
and ask; do not look for another route to the same file. It inspects text, so it cannot catch everything.

## Working here

- `python -m pytest -q` must pass before any commit. Never weaken a test to make it pass.
- Core code is standard library only. `anthropic` is imported only when the radar makes a call.
- When unsure, fail closed: bad data, a refused model call or an unreadable file means less risk.
- Runtime files live in `runtime/` (not committed). `reports/trials.csv` and `memory/trade_ledger.jsonl`
  are append-only and written by `validation/idea_lab.py` and `memory/weekly_memo.py`.
- `hive_trader/` is the earlier paper bot, with its own risk layer and kill switch. The desk does not
  import it and does not replace its limits.
- Agents in `.claude/agents/`: `regime-analyst`, `sleeve-engineer`, `red-team-skeptic`,
  `post-mortem-auditor`. Whoever builds a sleeve does not approve it; `red-team-skeptic` reviews it.
