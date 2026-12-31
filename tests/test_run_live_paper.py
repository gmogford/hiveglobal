"""Gate enforcement tests for scripts/run_live_paper.py.

Verifies that the runner:
  - refuses to start (propagates GateError) when no approved.lock.json exists and
    --skip-gate is not passed
  - passes skip_gate=True to build_loop and logs a loud warning when --skip-gate is passed
"""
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
