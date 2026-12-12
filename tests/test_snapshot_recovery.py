import json
import sqlite3
import tarfile
from datetime import date, datetime

import pytest

from forward_cb import corrections, feed, monthly, runner
from server import backup


def test_archive_drill_verifies_history_sqlite_and_contents(tmp_path):
    source = tmp_path / "source"
    books = source / "quant-cb/forward-v1"
    books.mkdir(parents=True)
    (books / "registration.json").write_text('{"valid":true}')
    (books / ".lock").touch()
    with sqlite3.connect(books / "operations.sqlite") as conn:
        conn.execute("CREATE TABLE test(i INTEGER)")
        conn.execute("INSERT INTO test VALUES(3)")
    staged = tmp_path / "stage"
    baseline = tmp_path / "history"
    baseline.write_bytes(b"frozen")
    files = backup.copy_state(source, staged)
    assert len(files) == 2
    receipt = dict(files=files, history=backup.digest(baseline), version=1)
    (staged / "backup.json").write_text(json.dumps(receipt))

    def package():
        path = tmp_path / "sample.tar.gz"
        with tarfile.open(path, "w:gz") as out:
            for name in [backup.RECEIPT, *files]:
                out.add(staged / name, arcname=name)
        return path

    archive = package()
    target = tmp_path / "restored"
    assert backup.restore(archive, target, baseline) == receipt
    with sqlite3.connect(target / "quant-cb/forward-v1/operations.sqlite") as conn:
        assert conn.execute("SELECT * FROM test").fetchall() == [(3,)]
    with pytest.raises(FileExistsError):
        backup.restore(archive, target, baseline)
    damaged = tmp_path / "damaged"
    baseline.write_bytes(b"bad")
    with pytest.raises(ValueError, match="history"):
        backup.restore(archive, damaged, baseline)
    baseline.write_bytes(b"frozen")
    (staged / "quant-cb/forward-v1/registration.json").write_bytes(b"tamper")
    with pytest.raises(ValueError, match="hash"):
        backup.restore(package(), damaged, baseline)
    assert not damaged.exists()


def test_signed_correction_retry_is_bound_to_patch_source_and_outputs(
    tmp_path, monkeypatch
):
    day = date(2030, 12, 31)
    books = tmp_path / "forward-v1"
    key = "2030-12"
    corrections.write(
        books / "days" / str(day) / "meta.json",
        {"recorded_at": "first", "recovered": False},
    )
    corrections.write(books / "months" / key / "meta.json", {"through": str(day)})
    corrections.write(books / "published" / (key + ".json"), {"commit": "old"})
    path = tmp_path / "forward-inputs" / str(day)
    corrections.write(path / "manifest.json", {"old": True})
    patch = tmp_path / "patch"
    replaced = patch / "forward-inputs" / str(day)
    replaced.mkdir(parents=True)
    part = replaced / "cb_daily.parquet"
    part.write_bytes(b"replacement")
    raw = patch / "market" / str(day)
    raw.mkdir(parents=True)
    (raw / "cb_daily.csv").write_text("close")
    (raw / "notices.json").write_text("[]")
    corrections.write(
        replaced / "manifest.json",
        dict(
            day=str(day),
            files={part.name: feed.file_hash(part)},
            quotes_sha256=feed.file_hash(raw / "cb_daily.csv"),
            notices_sha256=feed.file_hash(raw / "notices.json"),
        ),
    )

    def compute(work, *_):
        corrections.write(work / "forward-v1/days" / str(day) / "meta.json", {})

    def render(*args):
        (args[-1] / "report.md").write_text("report")

    monkeypatch.setattr(monthly, "render_month", render)
    args = (
        tmp_path,
        "signed-fix",
        day,
        "new",
        "reason",
        patch,
        [day],
        dict(base="old", revision="r"),
        datetime.now(runner.TZ),
    )

    def stop(*_):
        raise OSError("lost")

    with pytest.raises(OSError, match="lost"):
        corrections.version(*args, compute=compute, publisher=stop)

    def resume():
        return corrections.version(*args, compute=compute, publisher=lambda *_: "ok")

    part.write_bytes(b"other")
    with pytest.raises(ValueError, match="不同的登记"):
        resume()
    part.write_bytes(b"replacement")
    committed = (
        books / "corrections/signed-fix/state/forward-v1/months" / key / "report.md"
    )
    committed.write_text("tamper")
    with pytest.raises(ValueError, match="暂存"):
        resume()
    committed.write_text("report")
    extra = path / "different"
    extra.write_text("source changed")
    with pytest.raises(ValueError, match="不同的登记"):
        resume()
    extra.unlink()
    assert not (books / "active.json").exists()
    assert resume()["patch_sha256"]
    assert corrections.json_read(books / "active.json")["id"] == "signed-fix"


def test_daily_recovers_older_books_before_latest_valuation(tmp_path, monkeypatch):
    import forward_monitor as monitor

    days = [date(2026, 11, 27), date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)]
    monkeypatch.setattr(monitor, "session_calendar", lambda *_: days)
    monkeypatch.setattr(monitor, "day_report", lambda *_: None)
    done = []

    def sync(root, d):
        if d == days[2]:
            raise ValueError("unavailable")

    monkeypatch.setattr(feed, "sync_day", sync)
    monkeypatch.setattr(runner, "process_day", lambda root, f, d, *_: done.append(d))
    with pytest.raises(ValueError, match="unavailable"):
        runner.execute(
            "daily",
            tmp_path,
            datetime(2026, 12, 7, 19, tzinfo=runner.TZ),
            registration_fn=lambda *_: {"effective": "2026-12-01T15:00:00+08:00"},
            client=object(),
        )
    assert done == [days[1]]


def test_cross_year_and_first_weekend():
    first = date(2026, 12, 4)
    sessions = [first, date(2026, 12, 31), date(2027, 1, 4)]
    assert runner.close_flags(sessions, sessions[1]) == (True, True)
    assert not list(
        runner.monthly_ready(sessions[:2], first, date(2027, 1, 1), sessions)
    )
    assert list(
        runner.monthly_ready(sessions[:2], first, date(2027, 1, 2), sessions)
    ) == [("2026-12", sessions[1])]
