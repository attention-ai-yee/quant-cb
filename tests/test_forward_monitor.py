import json
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import forward_monitor as monitor


def test_holiday_week_waits_for_last_session():
    mon, thu = date(2026, 12, 7), date(2026, 12, 10)
    calendar = [mon, thu]
    assert list(monitor.periods("weekly", calendar, mon, mon, mon)) == []
    assert list(monitor.periods("weekly", calendar, mon, thu, thu)) == [
        (str(mon), calendar)
    ]


def test_monthly_first_weekend_and_partial_first_month():
    start = date(2026, 11, 30)
    sessions = [start, date(2026, 12, 1)]
    fri, sat = date(2026, 12, 4), date(2026, 12, 5)
    assert list(monitor.periods("monthly", sessions, start, fri, fri)) == []
    assert list(monitor.periods("monthly", sessions, start, sat, sat)) == [
        ("2026-11", [start])
    ]


def test_rollup_waits_for_complete_daily_evidence_and_is_idempotent(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(monitor, "STATE", tmp_path)
    days = [date(2026, 12, 3), date(2026, 12, 4)]
    key = "2026-11-30"
    dest = tmp_path / "reports" / "weekly" / f"{key}.md"
    for day in days:
        with pytest.raises(FileNotFoundError):
            monitor.rollup("weekly", key, days)
        assert not dest.exists()
        row = {
            "day": str(day),
            "traded": 310,
            "notices": 12,
            "vwap": 0,
            "prices": 0,
            "missing": 2,
            "checked": 2,
            "mismatches": 0,
        }
        monitor.save(tmp_path / "market" / str(day) / "summary.json", json.dumps(row))
    monitor.rollup("weekly", key, days)
    assert all(str(d) in dest.read_text(encoding="utf8") for d in days)
    before = dest.stat().st_mtime_ns
    monitor.rollup("weekly", key, days)
    assert before == dest.stat().st_mtime_ns
