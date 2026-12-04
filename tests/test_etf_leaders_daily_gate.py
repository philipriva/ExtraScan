"""Unit tests for the ETF Leaders fail-closed Daily session gate.

No network and no Sheet writes. The gate reads Daily yellowALL / whiteballALL
column C stamps ('YYYY-MM-DD EOD ET') already written by run_extrascan.
"""
from datetime import date

import write_etf_leaders as m


EXP = date(2026, 12, 3)
ASOF = "2026-12-03 EOD ET"
ASOF_OLD = "2026-12-02 EOD ET"


def _tabs(yellow=None, white=None):
    return {"yellowALL": yellow, "whiteballALL": white}


def test_parse_daily_asof():
    assert m.parse_daily_asof("2026-12-03 EOD ET") == EXP
    assert m.parse_daily_asof("2026-12-03 eod et") == EXP
    assert m.parse_daily_asof("2026-12-03") == EXP
    assert m.parse_daily_asof("  2026-12-03 EOD ET  ") == EXP
    assert m.parse_daily_asof("") is None
    assert m.parse_daily_asof("not a date") is None
    assert m.parse_daily_asof("12/03/2026") is None
    assert m.parse_daily_asof("2026-12-03 16:00 ET") is None


def test_gate_match_both_tabs():
    ok, msg = m.evaluate_daily_session_gate(_tabs([ASOF, ASOF], [ASOF]), EXP)
    assert ok is True
    assert "FAIL-CLOSED" not in msg
    assert "session=2026-12-03" in msg
    assert "expected=2026-12-03" in msg


def test_gate_match_one_tab_empty():
    ok, msg = m.evaluate_daily_session_gate(_tabs([ASOF], []), EXP)
    assert ok is True
    assert "whiteballALL=empty" in msg

    ok, msg = m.evaluate_daily_session_gate(_tabs([], [ASOF]), EXP)
    assert ok is True
    assert "yellowALL=empty" in msg


def test_gate_mismatch():
    ok, msg = m.evaluate_daily_session_gate(_tabs([ASOF_OLD], [ASOF_OLD]), EXP)
    assert ok is False
    assert msg.startswith("FAIL-CLOSED:")
    assert "Daily session=2026-12-02" in msg
    assert "expected=2026-12-03" in msg
    assert "not writing G/H" in msg


def test_gate_unreadable_missing_and_garbage():
    ok, msg = m.evaluate_daily_session_gate(_tabs(None, None), EXP)
    assert ok is False
    assert msg.startswith("FAIL-CLOSED:")
    assert "Daily session=unreadable" in msg
    assert "expected=2026-12-03" in msg
    assert "not writing G/H" in msg

    ok, msg = m.evaluate_daily_session_gate(_tabs(["yesterday"], [ASOF]), EXP)
    assert ok is False
    assert "Daily session=unreadable" in msg

    ok, msg = m.evaluate_daily_session_gate(_tabs([ASOF, ASOF_OLD], [ASOF]), EXP)
    assert ok is False
    assert "Daily session=unreadable" in msg
    assert "yellowALL=mixed" in msg


def test_gate_both_empty_and_disagreeing_tabs():
    ok, msg = m.evaluate_daily_session_gate(_tabs([], []), EXP)
    assert ok is False
    assert "Daily session=unreadable" in msg

    ok, msg = m.evaluate_daily_session_gate(_tabs([ASOF], [ASOF_OLD]), EXP)
    assert ok is False
    assert "Daily session=mixed" in msg
    assert "expected=2026-12-03" in msg
    assert "not writing G/H" in msg


def test_main_does_not_write_when_gate_fails(monkeypatch):
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON", "{}")
    monkeypatch.setattr(m, "last_complete_us_session_date", lambda now=None: EXP)
    monkeypatch.setattr(
        m,
        "read_daily_asof_columns",
        lambda *a, **k: _tabs([ASOF_OLD], [ASOF_OLD]),
    )
    writes: list = []
    monkeypatch.setattr(m, "write_column", lambda *a, **k: writes.append(("col", a, k)) or 0)
    monkeypatch.setattr(m, "write_all_union_h", lambda *a, **k: writes.append("H") or [])
    rc = m.main(["--sheet-id", "dummy"])
    assert rc == 4
    assert writes == []
