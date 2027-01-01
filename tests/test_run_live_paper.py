"""Gate enforcement tests for scripts/run_live_paper.py.

Verifies that the runner:
  - refuses to start (propagates GateError) when no approved.lock.json exists and
    --skip-gate is not passed
  - passes skip_gate=True to build_loop and logs a loud warning when --skip-gate is passed
"""
import json
import logging
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"


def _load_runner():
    """Load run_live_paper as a fresh module each call (avoids import-cache side effects)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "run_live_paper", _SCRIPTS_DIR / "run_live_paper.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _StopAfterBuild(BaseException):
    """Sentinel: raised by mock feed.start() to halt main() right after build_loop succeeds.

    BaseException so it bypasses every 'except Exception' guard in the runner.
    """


def test_runner_refuses_without_approval_lock(tmp_path, monkeypatch):
    """Without --skip-gate, GateError from build_loop propagates; the runner does not start."""
    from hive_trader.review.gate import GateError

    monkeypatch.setattr(sys, "argv", [
        "run_live_paper", "--equity", "1000", "--runtime", str(tmp_path),
    ])
    runner = _load_runner()

    with patch("hive_trader.app.build_loop", side_effect=GateError("no approved lock")) as mock_build:
        with pytest.raises(GateError, match="no approved lock"):
            runner.main()

    # Confirm skip_gate was False — the gate was given a chance to run
    _, kwargs = mock_build.call_args
    assert kwargs.get("skip_gate", False) is False


def test_runner_skip_gate_bypasses_gate_and_warns(tmp_path, monkeypatch, caplog):
    """--skip-gate passes skip_gate=True to build_loop and emits a WARNING before the run."""
    monkeypatch.setattr(sys, "argv", [
        "run_live_paper", "--skip-gate", "--equity", "1000", "--runtime", str(tmp_path),
    ])
    runner = _load_runner()

    mock_loop = MagicMock()
    mock_loop.pcfg.candle_ms = 300_000
    mock_loop.risk.restored = False

    with caplog.at_level(logging.WARNING, logger="run_live_paper"), \
         patch("hive_trader.app.build_loop", return_value=mock_loop) as mock_build, \
         patch("hive_trader.feeds.hyperliquid.HyperliquidFeed") as mock_feed_cls:

        mock_feed_cls.return_value.start.side_effect = _StopAfterBuild

        with pytest.raises(_StopAfterBuild):
            runner.main()

    # build_loop must have received skip_gate=True
    _, kwargs = mock_build.call_args
    assert kwargs.get("skip_gate") is True

    # A WARNING-level message mentioning the bypass must have been emitted
    warn_records = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert any("skip" in r.message.lower() or "bypass" in r.message.lower()
               for r in warn_records), (
        f"expected skip-gate warning; got: {[r.message for r in warn_records]}"
    )


def test_heartbeat_logs_mid_prices_and_warns_on_zero_books(caplog):
    """_heartbeat emits one INFO line and WARNs for traded symbols with 0 book updates."""
    runner = _load_runner()

    traded = ["BTC", "SOL"]
    all_syms = ["BTC", "SOL", "ETH"]
    now_ms = 1_000_000_000_000

    counts = {"BTC": 142, "SOL": 0, "ETH": 23}
    last_mid = {"BTC": 49556.5, "ETH": 2500.0}  # SOL has no book yet
    last_book_ts = {"BTC": now_ms - 850, "ETH": now_ms - 2000}

    with caplog.at_level(logging.INFO, logger="run_live_paper"):
        runner._heartbeat(traded, all_syms, counts, last_mid, last_book_ts, now_ms)

    info_hbs = [m for m in caplog.messages if "heartbeat:" in m and "mid=" in m]
    assert len(info_hbs) == 1, f"expected 1 heartbeat INFO line; got {info_hbs}"
    hb = info_hbs[0]

    assert "49556.50" in hb
    assert "850ms" in hb
    assert "books_60s=142" in hb

    # SOL had zero books — must warn
    sol_warns = [r for r in caplog.records
                 if r.levelno >= logging.WARNING and "SOL" in r.getMessage()]
    assert len(sol_warns) == 1
    msg = sol_warns[0].getMessage()
    assert "0 book" in msg

    # ETH is context-only — must NOT warn even though it has no warning trigger
    eth_warns = [r for r in caplog.records
                 if r.levelno >= logging.WARNING and "ETH" in r.getMessage()]
    assert len(eth_warns) == 0


def test_heartbeat_writes_status_file(tmp_path):
    runner = _load_runner()
    now_ms = 1_000_000_000_000
    path = tmp_path / "status.json"
    runner._heartbeat(["BTC", "SOL"], ["BTC", "SOL", "ETH"], {"BTC": 142, "ETH": 23},
                      {"BTC": 49556.5, "ETH": 2500.0}, {"BTC": now_ms - 850, "ETH": now_ms - 2000},
                      now_ms, status_path=path)
    assert json.loads(path.read_text()) == {
        "ts_ms": now_ms, "mode": "paper", "symbols": {
            "BTC": {"mid": 49556.5, "last_book_ts_ms": now_ms - 850, "books_60s": 142},
            "SOL": {"mid": None, "last_book_ts_ms": None, "books_60s": 0},
            "ETH": {"mid": 2500.0, "last_book_ts_ms": now_ms - 2000, "books_60s": 23}}}
    assert [p.name for p in tmp_path.iterdir()] == ["status.json"]


def test_heartbeat_survives_status_write_failure(tmp_path, caplog):
    """An unwritable status file must not propagate: it would shut the trading loop down."""
    runner = _load_runner()
    with caplog.at_level(logging.WARNING, logger="run_live_paper"):
        runner._heartbeat(["BTC"], ["BTC"], {"BTC": 1}, {"BTC": 1.0}, {"BTC": 1}, 2,
                          status_path=tmp_path / "missing" / "status.json")
    assert "status write failed" in caplog.text


def test_runner_restored_book_log_format(tmp_path, monkeypatch, caplog):
    """Startup logging with a restored book must format without error.

    '%.2%%' (invalid) raised ValueError in logging; the correct form is '%.2f%%'
    with drawdown multiplied by 100 before passing.  This test fails if the format
    string reverts to the broken version: getMessage() raises ValueError, which
    propagates when caplog.messages is evaluated.
    """
    monkeypatch.setattr(sys, "argv", [
        "run_live_paper", "--skip-gate", "--equity", "1000", "--runtime", str(tmp_path),
    ])
    runner = _load_runner()

    mock_loop = MagicMock()
    mock_loop.pcfg.candle_ms = 300_000
    mock_loop.risk.restored = True
    mock_loop.risk.equity.return_value = 9_800.0
    mock_loop.risk.drawdown.return_value = 0.02   # 2 % expressed as a fraction

    with caplog.at_level(logging.INFO, logger="run_live_paper"), \
         patch("hive_trader.app.build_loop", return_value=mock_loop), \
         patch("hive_trader.feeds.hyperliquid.HyperliquidFeed") as mock_feed_cls:

        mock_feed_cls.return_value.start.side_effect = _StopAfterBuild

        with pytest.raises(_StopAfterBuild):
            runner.main()

    # caplog.messages calls getMessage() on every record; raises if format string is broken
    messages = caplog.messages
    resumed = [m for m in messages if "resumed saved book" in m]
    assert len(resumed) == 1, f"expected exactly one 'resumed saved book' log line; got {resumed}"
    assert "2.00%" in resumed[0], (
        f"drawdown must appear as a percentage (e.g. '2.00%'); got: {resumed[0]!r}"
    )
