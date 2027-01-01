"""Runs the real app headlessly. Skipped unless the dashboard extra is installed."""
import json
import shutil
import sys
from pathlib import Path

import pytest

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
FIX = ROOT / "tests" / "fixtures"


@pytest.fixture
def runtime(tmp_path):
    rt = tmp_path / "runtime" / "live_paper"
    rt.mkdir(parents=True)
    for name in ("ledger.jsonl", "risk_state.json", "killswitch.json", "status.json"):
        shutil.copy(FIX / f"sample_{name}", rt / name)
    d = rt.parent / "reviews" / "2027-01-01"
    d.mkdir(parents=True)
    shutil.copy(FIX / "sample_proposal.json", d / "proposal.json")
    return rt


def _run(monkeypatch, runtime):
    monkeypatch.setattr(sys, "argv", ["app.py", "--runtime", str(runtime)])
    at = AppTest.from_file(str(ROOT / "dashboard" / "app.py"), default_timeout=30).run()
    assert not at.exception, at.exception
    return at


def _button(at, label):
    return next(b for b in at.sidebar.button if b.label == label)


def _tripped(runtime):
    return json.loads((runtime / "killswitch.json").read_text())["tripped"]


def test_app_renders_populated_runtime(monkeypatch, runtime):
    at = _run(monkeypatch, runtime)
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Mode"] == "paper"
    assert metrics["Kill switch"] == "armed / ok"
    assert "ETH no book" in metrics["Feed"]
    assert metrics["Brier skill (independent)"] == "0.0380"
    positions = next(d.value for d in at.dataframe if "unrealised_pnl" in d.value.columns)
    assert list(positions["symbol"]) == ["SOL"]  # the closed BTC position is hidden
    assert positions["unrealised_pnl"][0] == pytest.approx(7.5)
    assert not [w for w in at.warning if "disagree" in w.value]


def test_app_renders_empty_runtime(monkeypatch, tmp_path):
    at = _run(monkeypatch, tmp_path / "live_paper")
    metrics = {m.label: m.value for m in at.metric}
    assert metrics["Mode"] == "unknown"
    assert metrics["Runner"] == "stopped"
    assert metrics["Kill switch"] == "TRIPPED"
    infos = [i.value for i in at.info]
    for text in ("No saved book yet", "No nightly review yet", "No open escalations"):
        assert text in infos


def test_app_warns_when_ledger_and_book_disagree(monkeypatch, runtime):
    p = runtime / "risk_state.json"
    p.write_text(json.dumps({**json.loads(p.read_text()), "cash": 1.0}))
    at = _run(monkeypatch, runtime)
    assert [w for w in at.warning if "disagree" in w.value]


def test_trip_requires_typed_confirmation(monkeypatch, runtime):
    at = _run(monkeypatch, runtime)
    _button(at, "Trip kill switch").click().run()
    assert _tripped(runtime) is False
    at.sidebar.text_input[0].input("confirm")
    _button(at, "Confirm trip").click().run()
    assert _tripped(runtime) is False
    at.sidebar.text_input[0].input("CONFIRM")
    _button(at, "Confirm trip").click().run()
    assert not at.exception
    assert _tripped(runtime) is True
    assert at.sidebar.error[0].value.startswith("Kill switch: TRIPPED")


def test_trip_failure_is_reported(monkeypatch, runtime):
    at = _run(monkeypatch, runtime)
    _button(at, "Trip kill switch").click().run()

    def fail(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr("dashboard.killswitch.trip", fail)
    at.sidebar.text_input[0].input("CONFIRM")
    _button(at, "Confirm trip").click().run()
    assert "TRIP FAILED" in at.sidebar.error[0].value
    assert _tripped(runtime) is False


def _traces(at):
    return [t for c in at.get("plotly_chart") for t in json.loads(c.proto.spec)["data"]]


def test_first_candle_is_visible(monkeypatch, runtime):
    """A line needs two points, so a lone first candle must be drawn as a marker."""
    p = runtime / "ledger.jsonl"
    p.write_text("\n".join(p.read_text().splitlines()[:2]) + "\n")  # one BTC and one SOL mark
    lines = [t for t in _traces(_run(monkeypatch, runtime)) if t["name"] in ("Equity", "Mid")]
    assert [t["mode"] for t in lines] == ["lines+markers"] * 3


def test_current_equity_label_is_not_clipped(monkeypatch, runtime):
    current = next(t for t in _traces(_run(monkeypatch, runtime)) if t["name"] == "Current")
    assert current["cliponaxis"] is False
