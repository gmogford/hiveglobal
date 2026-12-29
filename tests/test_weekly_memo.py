import json
from datetime import date

import pytest

from memory import weekly_memo
from memory.weekly_memo import FIELDS, LEDGER, append, build_memo, load
from radar.regime_radar import Regime

SUNDAY = date(2026, 12, 27)


def rec(tid="t1", closed="2026-12-22T10:00:00+00:00", **kw):
    return {"trade_id": tid, "pod": "trend", "symbol": "BTC", "regime_at_entry": "QUIET_TREND", "side": "long",
            "opened_at": "2026-12-01T00:00:00+00:00", "closed_at": closed, "net_return": 0.01, "net_r": 1.0,
            "thesis": "t", "what_happened": "w", "root_cause": "THESIS_RIGHT", "lesson_id": "wait-for-close",
            "lesson": "Wait for the close.", "proposed_change": None, **kw}


def test_committed_ledger_is_valid_and_its_schema_matches_the_code():
    load()
    schema = json.loads(LEDGER.read_text().splitlines()[0])
    assert set(schema["fields"]) == FIELDS
    for k, allowed in weekly_memo.ENUMS.items():
        assert set(schema["fields"][k].split(" | ")) == allowed
    assert weekly_memo.ENUMS["regime_at_entry"] == {r.value for r in Regime}


def test_append_only(tmp_path):
    p = tmp_path / "l.jsonl"
    p.write_text("")
    append(rec(), p)
    before = p.read_text()
    with pytest.raises(ValueError, match="already recorded"):
        append(rec(net_r=5.0), p)
    assert p.read_text() == before
    append(rec("t2"), p)
    assert p.read_text().startswith(before) and len(load(p)) == 2


@pytest.mark.parametrize("bad", [
    {"root_cause": "BAD_LUCK"}, {"net_r": float("nan")}, {"net_r": True}, {"lesson": " "}, {"lesson_id": "Not Kebab"},
    {"closed_at": "2026-12-22T10:00:00"}, {"closed_at": "2026-11-01T00:00:00+00:00"}, {"extra": 1}])
def test_invalid_records_rejected(tmp_path, bad):
    p = tmp_path / "l.jsonl"
    p.write_text("")
    with pytest.raises(ValueError):
        append(rec(**bad), p)
    assert p.read_text() == ""


@pytest.mark.parametrize("line", ['{"trade_id": "x"', "[]", "3"])
def test_damaged_ledger_is_an_error(tmp_path, line):
    p = tmp_path / "l.jsonl"
    p.write_text(line)
    with pytest.raises(ValueError, match="line 1"):
        load(p)


def test_memo_window_and_compounding():
    rows = [rec("old", "2026-12-10T00:00:00+00:00"),
            rec("first", "2026-12-20T00:00:00+00:00", net_return=-0.02, net_r=-1.0, proposed_change="Widen stop"),
            rec("last", "2026-12-26T23:59:59+00:00", lesson_id="new-one", lesson="Something new."),
            rec("next", "2026-12-27T00:00:00+00:00", pod="future")]
    m = build_memo(rows, SUNDAY)
    assert "| trend | 2 | 50% | -50.0 bps | +0.00 |" in m
    assert m.index("**wait-for-close** (seen 2 times in all)") < m.index("**new-one** (new)")
    assert "Widen stop (from first)" in m and "future" not in m
    assert build_memo(rows[::-1], SUNDAY) == m


def test_memo_empty_week_and_wrong_day():
    assert "No trades closed" in build_memo([], SUNDAY)
    with pytest.raises(ValueError, match="not a Sunday"):
        build_memo([], date(2026, 12, 28))
