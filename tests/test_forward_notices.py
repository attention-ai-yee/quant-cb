import json
from datetime import date, datetime

import pandas as pd
import pytest

from forward_cb import notices
from quant_cb.v1_rules import disclosure_days


def fake_notice(name, when):
    return {
        "id": name,
        "issuer": "001111",
        "time": int(when.timestamp() * 1000),
        "path": f"announcement/{name}.pdf",
        "title": "测试转债提前赎回",
        "name": "测试",
    }


def capture(state, day, rows):
    root = state / "market" / str(day)
    root.mkdir(parents=True)
    orig = root / "notices.json"
    orig.write_text(json.dumps(rows), encoding="utf8")
    (root / "summary.json").write_text(
        json.dumps({"collected": f"{day}T18:00:00+08:00"}), encoding="utf8"
    )
    return orig


def test_friday_after_task_is_seen_monday_once_with_frozen_disclosure_lag(tmp_path):
    thu, fri, mon, tue = [
        date.fromisoformat(d)
        for d in ("2031-12-04", "2031-12-05", "2031-12-08", "2031-12-09")
    ]
    at = lambda day, h: datetime.combine(day, datetime.min.time(), notices.TZ).replace(
        hour=h
    )
    early = fake_notice("early", at(fri, 0))
    late = fake_notice("late", at(fri, 21))
    today = fake_notice("date-only", at(mon, 0))
    original = capture(tmp_path, fri, [early])
    capture(tmp_path, mon, [today])
    capture(tmp_path, tue, [])
    observed = []

    def collect(_, lo, hi):
        observed.append((lo, hi))
        return {fri: [early], mon: [early, late, today], tue: [today]}[hi]

    assert notices.observe(tmp_path, thu, fri, query=collect, observed=at(fri, 18))[
        0
    ] == [early]
    rows, path = notices.observe(
        tmp_path, fri, mon, query=collect, observed=at(mon, 18)
    )
    assert {r["id"] for r in rows} == {"late", "date-only"}
    archive = notices.read(path)
    assert archive["window_count"] == 3
    assert {r["notice"]["id"]: r["source"] for r in archive["released"]} == {
        "late": "overlap-index",
        "date-only": "daily-index",
    }
    # The base PIT enforces both date-only lag and the actual observation floor.
    frame = pd.DataFrame(
        [
            {"ann_date": r["public_time"][:10], "available_date": str(mon)}
            for r in archive["released"]
        ]
    )
    assert set(disclosure_days(frame, 1).available_date) == {"20311208", "20311209"}
    old = path.read_bytes()
    assert (
        notices.observe(
            tmp_path, fri, mon, query=lambda *_: pytest.fail("rerun read the network")
        )[0]
        == rows
    )
    assert path.read_bytes() == old and json.loads(original.read_text()) == [early]
    assert (
        notices.observe(tmp_path, mon, tue, query=collect, observed=at(tue, 18))[0]
        == []
    )
    assert observed == [(thu, fri), (fri, mon), (mon, tue)]


def test_late_catch_up_cannot_backdate_first_sighting(tmp_path):
    days = [date(2031, 12, d) for d in (8, 9, 10, 11)]
    first_seen = datetime(2031, 12, 10, 18, 0, tzinfo=notices.TZ)
    late = fake_notice("missed", datetime(2031, 12, 8, 20, tzinfo=notices.TZ))
    for day in days[1:]:
        capture(tmp_path, day, [])
    rows, arch = notices.observe(
        tmp_path, days[0], days[1], query=lambda *_: [late], observed=first_seen
    )
    assert rows == [] and notices.read(arch)["pending"][0]["notice"] == late
    rows, _ = notices.observe(
        tmp_path, days[1], days[2], query=lambda *_: [], observed=first_seen
    )
    assert rows == [late]
    rows, _ = notices.observe(
        tmp_path,
        days[2],
        days[3],
        query=lambda *_: [],
        observed=first_seen.replace(day=11),
    )
    assert rows == []
