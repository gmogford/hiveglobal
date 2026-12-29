#!/usr/bin/env python3
"""One-screen morning brief, built by code from the desk's own files.

    python -m engine.brief      writes runtime/desk/brief.md

At most three suggested actions. It changes nothing: each one waits for a human yes.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from kernel.circuit_breaker import LOCK_NAME, STATE_NAME
from risk.risk_wall import stop_requested
from shadow.shadow_book import RoundTrip, rolling_expectancy
from validation.idea_lab import ROOT, IdeaLab

DAY_MS = 86_400_000


def _json(path: Path) -> dict:
    return json.loads(path.read_text()) if path.exists() else {}


def build_brief(lab: IdeaLab, desk: Path, now_ms: int) -> str:
    engine, breaker = _json(desk / "engine_state.json"), _json(desk / STATE_NAME)
    winners = lab.winners()
    state = "RED" if (desk / LOCK_NAME).exists() else breaker.get("state", "not started")
    trips = [RoundTrip(**t) for t in engine.get("book", {}).get("round_trips", [])]
    log = desk / "risk.log"
    notes = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
    recent = [n for n in notes if n["ts_ms"] > now_ms - DAY_MS]
    latest = {r["idea_id"]: r for r in lab.rows()}  # newest row per idea

    actions = []
    if state == "RED":
        why = "; ".join(breaker.get("reasons", [])) or "see the lock file"
        actions.append(f"Review the loss before clearing the breaker lock. Tripped by: {why}")
    if stop_requested(desk):
        actions.append("STOP.flag is set. Remove it when you want new entries again.")
    actions += [f"Keep {i} paused, resume it or bury it. Paused because: {why}"
                for i, why in sorted(engine.get("paused", {}).items())]
    actions += [f"Decide whether to open the holdout for {i}. It passed BUILD; the holdout can be used only once."
                for i, r in latest.items() if r["stage"] == "BUILD" and r["passed"] == "True"]

    lines = [f"# Desk brief: {datetime.fromtimestamp(now_ms / 1000, timezone.utc):%Y-%m-%d %H:%M} UTC", "",
             f"- Breaker: {state}"]
    if engine:
        lines.append(f"- Paper equity at last save: {engine['equity']:,.2f} "
                     f"({engine['equity'] / engine['start_equity'] - 1:+.2%} since the start)")
    lines += [f"- Ideas: {len(latest)} tested, {len(winners)} current winners",
              f"- Entries blocked and data warnings, last 24 hours: {len(recent)}",
              "", "## Paper results, last 30 days", ""]
    lines += [f"- {i}: {n} trades, {mean * 1e4:+.1f} bps each"
              + (f" (tested at {winners[i].stats.expectancy * 1e4:+.1f})" if i in winners else "")
              for i, (mean, n) in sorted(rolling_expectancy(trips, now_ms).items())] or ["No closed trades."]
    lines += ["", "## For your decision", ""]
    lines += [f"{n}. {a}" for n, a in enumerate(actions[:3], 1)] or ["Nothing needs you."]
    if len(actions) > 3:
        lines += ["", f"{len(actions) - 3} more not shown."]
    return "\n".join([*lines, ""])


if __name__ == "__main__":
    out = ROOT / "runtime" / "desk" / "brief.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(build_brief(IdeaLab(), out.parent, int(time.time() * 1000)))
    print(out)
