"""The dashboard trip, checked against the real risk layer (not a copy of its rules)."""
import json

import pytest
from helpers import risk

from dashboard import killswitch
from hive_trader.risk import KillSwitch, RiskManager
from hive_trader.types import Fill, Order


def _order(side="buy", reduce_only=False):
    return Order("c1", "SOL", side, 1.0, 100.0, reduce_only, 1, "entry")


@pytest.fixture
def running(tmp_path):
    (tmp_path / "killswitch.json").write_text('{"armed": true, "tripped": false, "reason": ""}')
    r = RiskManager(risk(tmp_path).limits, KillSwitch(tmp_path / "killswitch.json"), 10_000.0)
    r.on_mark("SOL", 100.0, 1)
    return r


def test_trip_blocks_running_risk_layer(tmp_path, running):
    assert running.pre_trade_check(_order(), 1) == (True, [])
    killswitch.trip(tmp_path)
    ok, reasons = running.pre_trade_check(_order(), 2)
    assert not ok
    assert reasons == ["kill switch tripped: operator-dashboard"]


def test_trip_still_allows_reduce_only_exit(tmp_path, running):
    running.on_fill(Fill("c0", "SOL", "buy", 1.0, 100.0, 0.0, 1, 0.0))
    killswitch.trip(tmp_path)
    assert running.pre_trade_check(_order("sell", reduce_only=True), 2) == (True, [])


def test_trip_writes_contract_and_leaves_no_temp_file(tmp_path):
    killswitch.trip(tmp_path)
    st = json.loads((tmp_path / "killswitch.json").read_text())
    assert (st["armed"], st["tripped"], st["reason"]) == (True, True, "operator-dashboard")
    assert isinstance(st["ts"], int)
    assert [p.name for p in tmp_path.iterdir()] == ["killswitch.json"]


def test_trip_write_failure_raises(tmp_path):
    with pytest.raises(OSError):
        killswitch.trip(tmp_path / "missing")
