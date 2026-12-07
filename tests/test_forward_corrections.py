from datetime import date, datetime

import pytest

from forward_cb import corrections, monthly, runner


def test_amendment_keeps_originals_and_resumes_publication(tmp_path, monkeypatch):
    state = tmp_path
    dates = [date(2031, 12, d) for d in (29, 30, 31)]
    recorded = "2031-12-31T18:15:00+08:00"
    books = state / "forward-v1"
    for day in dates:
        corrections.write(
            books / "days" / str(day) / "meta.json",
            {"recorded_at": recorded, "recovered": False},
        )
        (books / "days" / str(day) / "accounts.csv").write_text("old")
    key = "2031-12"
    corrections.write(books / "months" / key / "meta.json", {"through": str(dates[-1])})
    (books / "months" / key / "report.md").write_text("original")
    corrections.write(books / "published" / (key + ".json"), {"commit": "original"})
    now = datetime(2032, 1, 12, 16, tzinfo=runner.TZ)
    calls, sent = [], []

    def compute(work, first, d, sessions, record, today):
        calls.append(d)
        corrections.write(
            work / "forward-v1/days" / str(d) / "meta.json",
            {"recorded_at": "retry", "recovered": True},
        )
        (work / "forward-v1/days" / str(d) / "accounts.csv").write_text("amended")

    def render(work, first, end, out):
        (out / "report.md").write_text("reconciled")

    def send(_, folder, path):
        sent.append(path.as_posix())
        assert (folder / "correction.md").is_file()
        if len(sent) == 1:
            raise OSError("interrupted")
        return "new"

    monkeypatch.setattr(monthly, "render_month", render)
    args = (
        state,
        "fix-1",
        dates[1],
        "new-code",
        "修复计算错误",
        None,
        dates,
        {"base": "base", "revision": "sign"},
        now,
    )
    with pytest.raises(OSError, match="interrupted"):
        corrections.version(*args, compute=compute, publisher=send)
    assert not (books / "active.json").exists()
    assert (books / "months" / key / "report.md").read_text() == "original"
    registered = corrections.version(*args, compute=compute, publisher=send)
    assert registered["months"] == [key]
    assert calls == dates[1:] and sent == [key + "/corrections/fix-1"] * 2
    corrected = books / "corrections/fix-1/state/forward-v1/days"
    assert (corrected / str(dates[0]) / "accounts.csv").read_text() == "old"
    assert (corrected / str(dates[-1]) / "accounts.csv").read_text() == "amended"
    assert (books / "days" / str(dates[-1]) / "accounts.csv").read_text() == "old"
    meta = corrections.json_read(corrected / str(dates[-1]) / "meta.json")
    assert meta["recorded_at"] == recorded and not meta["recovered"]
    assert meta["corrected_at"] == now.isoformat()
    assert corrections.json_read(books / "active.json")["id"] == "fix-1"
    with pytest.raises(ValueError, match="已启用"):
        corrections.version(*args, compute=compute, publisher=send)


def test_bad_patch_cannot_modify_active_revision(tmp_path):
    d = date(2031, 12, 31)
    books = tmp_path / "forward-v1"
    corrections.write(
        books / "days" / str(d) / "meta.json",
        {"recorded_at": "original", "recovered": False},
    )
    patch = tmp_path / "patch"
    corrections.write(patch / "unknown/file.json", {})
    with pytest.raises(ValueError, match="替换输入目录"):
        corrections.version(
            tmp_path,
            "r2",
            d,
            "base",
            "修正公告",
            patch,
            [d],
            {"base": "base", "revision": "sign"},
            datetime(2032, 1, 2, tzinfo=runner.TZ),
        )
    assert not (books / "active.json").exists()
    assert not (books / "corrections/r2").exists()
    assert (
        corrections.json_read(books / "days" / str(d) / "meta.json")["recorded_at"]
        == "original"
    )


def test_preventive_repair_refuses_changed_ledger(tmp_path):
    day = date(2031, 12, 31)
    books = tmp_path / "forward-v1"
    original = books / "days" / str(day)
    corrections.write(
        original / "meta.json", {"recorded_at": "original", "recovered": False}
    )
    (original / "trades.csv").write_text("original")

    def compute(state, *args):
        revised = state / "forward-v1/days" / str(day)
        corrections.write(revised / "meta.json", {})
        (revised / "trades.csv").write_text("different")

    with pytest.raises(ValueError, match="未启用"):
        corrections.version(
            tmp_path,
            "repair",
            day,
            "new",
            "preventive",
            None,
            [day],
            {"base": "base", "revision": "sign"},
            datetime.now(runner.TZ),
            compute=compute,
            require_identical_ledgers=True,
        )
    assert (original / "trades.csv").read_text() == "original"
    assert not (books / "active.json").exists()
