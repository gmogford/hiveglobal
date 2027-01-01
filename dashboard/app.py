"""Localhost monitoring dashboard. Read-only except for the kill-switch trip.

Run from the repo root, so .streamlit/config.toml (localhost only) applies:
    uv run --extra dashboard streamlit run dashboard/app.py -- --runtime runtime/live_paper
"""
import argparse
import json
import sys
from pathlib import Path

import streamlit as st
from streamlit_autorefresh import st_autorefresh

# Streamlit puts dashboard/ on sys.path, not the repo root, and the project is not installed.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from dashboard import killswitch, panels, readers  # noqa: E402


def _parse_args() -> Path:
    ap = argparse.ArgumentParser()
    ap.add_argument("--runtime", default="runtime/live_paper")
    return Path(ap.parse_args().runtime)


def _sidebar_killswitch(runtime: Path) -> None:
    ks = readers.read_killswitch(runtime)
    if ks["tripped"]:
        st.session_state["ks_confirming"] = False
        st.error(f"Kill switch: TRIPPED ({ks['reason']})")
        return
    if st.button("Trip kill switch", type="primary"):
        st.session_state["ks_confirming"] = True
    if st.session_state.get("ks_confirming"):
        st.warning("Blocks new entries. Does not close open positions.")
        text = st.text_input("Type CONFIRM to proceed")
        if st.button("Confirm trip", type="primary") and text == "CONFIRM":
            try:
                killswitch.trip(runtime)
            except OSError as e:
                st.error(f"TRIP FAILED, kill switch not changed: {e}")
                return
            st.session_state["ks_confirming"] = False
            st.rerun()


def main() -> None:
    st.set_page_config(page_title="hive-trader", layout="wide")
    st_autorefresh(interval=10_000, key="refresh")
    runtime = _parse_args()
    limits = json.loads((ROOT / "config" / "limits.json").read_text())

    # First, so a panel error can never take the kill switch off the page.
    with st.sidebar:
        st.caption(str(runtime))
        _sidebar_killswitch(runtime)

    panels.panel_status_bar(runtime)
    st.divider()
    left, right = st.columns(2)
    with left:
        panels.panel_equity_curve(runtime, limits)
    with right:
        panels.panel_positions(runtime)
    left, right = st.columns(2)
    with left:
        panels.panel_price_chart(runtime, "BTC")
    with right:
        panels.panel_price_chart(runtime, "SOL")
    panels.panel_decisions(runtime)
    left, right = st.columns(2)
    with left:
        panels.panel_brier(runtime)
    with right:
        panels.panel_escalations(runtime)


main()
