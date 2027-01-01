"""Streamlit rendering. One function per panel; each reads what it needs on every refresh."""
from __future__ import annotations

import math
import time
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from dashboard import readers

LINE = "#257de0"
BUY = "#0aac23"
SELL = "#dc3c3d"
MUTED = "#8a8a8a"
EXIT_REASONS = ("stop", "take", "max_drawdown")
# Default metric text is large enough to cut off the kill-switch state and feed ages.
METRIC_CSS = """<style>[data-testid="stMetricValue"], [data-testid="stMetricValue"] * {
font-size: 1.15rem; white-space: normal; overflow: visible; }</style>"""


def _time(ms):
    return pd.to_datetime(ms, unit="ms", utc=True)


def _table(rows: list[dict]) -> None:
    st.dataframe(pd.DataFrame(rows), hide_index=True, column_config={
        "ts": st.column_config.DatetimeColumn("ts (UTC)", format="DD MMM HH:mm:ss")})


def _figure(height: int = 320, **layout) -> go.Figure:
    fig = go.Figure()
    fig.update_layout(height=height, margin=dict(l=10, r=10, t=10, b=10),
                      legend=dict(orientation="h", y=1.02, yanchor="bottom", x=0), **layout)
    return fig


def _line_mode(points: list) -> str:
    return "lines" if len(points) > 1 else "lines+markers"  # a lone point draws no line


def _reference_line(fig: go.Figure, y: float, name: str) -> None:
    fig.add_hline(y=y, line=dict(color=MUTED, width=1.5, dash="dash"),
                  annotation_text=f"{name}: {y:,.2f}", annotation_position="top left")


def panel_status_bar(runtime: Path) -> None:
    status = readers.read_status(runtime)
    ks = readers.read_killswitch(runtime)
    now_ms = int(time.time() * 1000)
    st.markdown(METRIC_CSS, unsafe_allow_html=True)
    mode, runner, heartbeat, feed, kill = st.columns([1, 1, 1, 3, 1.3])

    mode.metric("Mode", status["mode"] if status else "unknown")

    running = status is not None and not readers.is_stale(status, now_ms)
    runner.metric("Runner", "running" if running else "stopped")
    runner.markdown(":green[● heartbeat current]" if running else ":red[● no heartbeat in 90 s]")

    heartbeat.metric("Heartbeat", f"{max(0, now_ms - status['ts_ms']) // 1000}s ago" if status else "none")

    ages = []
    for sym, s in (status or {}).get("symbols", {}).items():
        last = s.get("last_book_ts_ms")
        ages.append(f"{sym} no book" if last is None else f"{sym} {status['ts_ms'] - last}ms")
    feed.metric("Feed", " | ".join(ages) or "none", help="Age of each order book at the last heartbeat")

    if ks["tripped"]:
        kill.metric("Kill switch", "TRIPPED")
        kill.markdown(":red[● entries blocked]")
    elif not ks["armed"]:
        kill.metric("Kill switch", "not armed")
        kill.markdown(":orange[● entries blocked]")
    else:
        kill.metric("Kill switch", "armed / ok")
        kill.markdown(":green[● entries allowed]")


def panel_equity_curve(runtime: Path, limits: dict) -> None:
    st.subheader("Equity")
    rs = readers.read_risk_state(runtime)
    if rs is None:
        st.info("No saved book yet")
        return
    points, final_cash = readers.equity_curve(readers.read_ledger(runtime), rs["start_equity"])
    now_ts, now_eq = readers.current_equity(rs, readers.read_status(runtime))

    fig = _figure(showlegend=False, yaxis_tickformat=",.0f", xaxis_title="UTC")
    fig.add_trace(go.Scatter(x=_time([t for t, _ in points]), y=[e for _, e in points], mode=_line_mode(points),
                             name="Equity", line=dict(color=LINE, width=2),
                             hovertemplate="%{x|%d %b %H:%M} UTC<br>%{y:,.2f}<extra></extra>"))
    fig.add_trace(go.Scatter(x=[_time(now_ts)], y=[now_eq], mode="markers+text", name="Current",
                             text=[f"{now_eq:,.2f}"], textposition="top center", cliponaxis=False,
                             marker=dict(color=LINE, size=10),
                             hovertemplate="Current: %{y:,.2f}<extra></extra>"))
    _reference_line(fig, rs["day_start_equity"] * (1 - limits["risk"]["max_daily_loss"]),
                    "Daily loss halt (today)")
    _reference_line(fig, rs["hwm"] * (1 - limits["risk"]["max_drawdown"]), "Max drawdown trip")
    st.plotly_chart(fig, key="equity")
    if abs(final_cash - rs["cash"]) > 0.01:
        st.warning("Ledger and saved book disagree; the curve may be wrong.")


def panel_price_chart(runtime: Path, symbol: str) -> None:
    st.subheader(f"{symbol} price")
    records = readers.read_ledger(runtime)
    marks = [r for r in records if r["kind"] == "mark" and r["symbol"] == symbol]
    if not marks:
        st.info(f"No {symbol} prices yet")
        return
    fills = [f for f in readers.fill_markers(records) if f["symbol"] == symbol]
    fig = _figure(yaxis_tickformat=",.10~g", xaxis_title="UTC")
    fig.add_trace(go.Scatter(x=_time([r["ts"] for r in marks]), y=[r["mid"] for r in marks], mode=_line_mode(marks),
                             name="Mid", line=dict(color=LINE, width=2),
                             hovertemplate="%{x|%d %b %H:%M} UTC<br>%{y:,.2f}<extra></extra>"))
    groups = (
        ("Buy entry", BUY, "triangle-up", 13, 1.0, lambda f: f["reason"] == "entry" and f["side"] == "buy"),
        ("Sell entry", SELL, "triangle-down", 13, 1.0, lambda f: f["reason"] == "entry" and f["side"] == "sell"),
        ("Exit", MUTED, "circle", 9, 0.7, lambda f: f["reason"] in EXIT_REASONS),
    )
    for name, color, shape, size, opacity, match in groups:
        hits = [f for f in fills if match(f)]
        if hits:
            fig.add_trace(go.Scatter(
                x=_time([f["ts"] for f in hits]), y=[f["price"] for f in hits], mode="markers", name=name,
                marker=dict(color=color, symbol=shape, size=size, opacity=opacity),
                customdata=[[f["side"], f["reason"]] for f in hits],
                hovertemplate="%{customdata[0]} (%{customdata[1]})<br>%{y:,.2f}<extra></extra>"))
    st.plotly_chart(fig, key=f"price_{symbol}")


def panel_decisions(runtime: Path) -> None:
    records = readers.read_ledger(runtime)
    decisions = [r for r in records if r["kind"] == "decision"][-50:]
    left, right = st.columns([3, 2])
    with left:
        st.subheader("Last 50 decisions")
        if decisions:
            _table([{
                "ts": _time(r["ts"]), "symbol": r["decision"]["symbol"], "verdict": r["decision"]["verdict"],
                "p_calibrated": r["decision"]["p_calibrated"], "reasons": "; ".join(r["decision"]["reasons"]),
            } for r in reversed(decisions)])
        else:
            st.info("No decisions yet")
    with right:
        st.subheader("Rejection reasons")
        counts = readers.rejection_reason_counts(records)
        if counts:
            fig = _figure(height=max(160, 60 + 36 * len(counts)), bargap=0.35, xaxis_title="Count")
            fig.add_trace(go.Bar(x=list(counts.values()), y=list(counts), orientation="h",
                                 marker=dict(color=LINE, cornerradius=4), text=list(counts.values()),
                                 textposition="outside", cliponaxis=False,
                                 hovertemplate="%{y}: %{x}<extra></extra>"))
            fig.update_yaxes(autorange="reversed")
            st.plotly_chart(fig, key="rejections")
        else:
            st.info("No rejections yet")


def panel_positions(runtime: Path) -> None:
    st.subheader("Positions")
    rs = readers.read_risk_state(runtime) or {"positions": {}}
    symbols = (readers.read_status(runtime) or {}).get("symbols", {})
    rows = []
    for sym, p in rs["positions"].items():
        if p["qty"] == 0:
            continue  # closed positions stay in the file
        mid = symbols.get(sym, {}).get("mid")
        rows.append({"symbol": sym, "qty": p["qty"], "avg_px": p["avg_px"], "current_mid": mid,
                     "unrealised_pnl": None if mid is None else p["qty"] * (mid - p["avg_px"]),
                     "stop_px": p["stop_px"], "take_px": p["take_px"]})
    if rows:
        _table(rows)
    else:
        st.info("No open positions")


def panel_brier(runtime: Path) -> None:
    st.subheader("Calibration")
    review = readers.read_latest_review(runtime)
    if review is None:
        st.info("No nightly review yet")
        return
    ev = review["evidence"]
    skill = ev["brier_skill_independent"]
    a, b, c = st.columns(3)
    a.metric("Brier skill (independent)", "n/a" if skill is None or math.isnan(skill) else f"{skill:.4f}")
    b.metric("Independent outcomes", ev["n_independent"])
    c.metric("Outcomes scored", ev["n_scored"])
    st.caption(f"Review of {review['date']}. Reviews are shared across runs; "
               f"check this one scored the {runtime.name} ledger.")
    st.markdown("**Raw calibration**")
    bins = ev["reliability_raw"]
    fig = _figure(xaxis=dict(title="Forecast probability", range=[0, 1]),
                  yaxis=dict(title="Observed frequency", range=[0, 1]))
    fig.add_trace(go.Scatter(x=[0, 1], y=[0, 1], mode="lines", name="Perfect calibration",
                             line=dict(color=MUTED, width=1.5, dash="dash"), hoverinfo="skip"))
    fig.add_trace(go.Scatter(x=[r["mean_p"] for r in bins], y=[r["freq"] for r in bins], mode="markers",
                             name="Observed", marker=dict(color=LINE, size=10),
                             customdata=[[r["bin"], r["n"]] for r in bins],
                             hovertemplate="Bin %{customdata[0]}, n=%{customdata[1]}<br>"
                                           "Forecast %{x:.2f}, observed %{y:.2f}<extra></extra>"))
    st.plotly_chart(fig, key="calibration")


def panel_escalations(runtime: Path) -> None:
    st.subheader("Open escalations")
    tickets = readers.read_open_escalations(runtime)
    if not tickets:
        st.info("No open escalations")
        return
    _table([{"ticket_id": t["id"], "symbol": t["symbol"], "ts": _time(t["ts"]),
             "reasons": "; ".join(t["reasons"])} for t in tickets])
    st.caption("A cleared ticket stays listed until the loop next tries to enter that symbol.")
