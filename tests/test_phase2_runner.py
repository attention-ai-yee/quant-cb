import subprocess
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest

from forward_cb import publication, runner


def test_signed_before_or_after_holiday_week_close():
    sessions = [date(2027, 4, d) for d in [7, 8, 12, 13, 14, 15, 16, 19]]
    bound = date(2027, 4, 16)
    assert (
        runner.first_signal(
            sessions, bound, datetime(2027, 4, 8, 14, 59, tzinfo=runner.TZ)
        )
        == sessions[1]
    )
    assert (
        runner.first_signal(
            sessions, bound, datetime(2027, 4, 8, 15, 0, tzinfo=runner.TZ)
        )
        == sessions[-2]
    )
    assert (
        runner.first_signal(
            sessions, date(2027, 4, 7), datetime(2027, 4, 7, 10, tzinfo=runner.TZ)
        )
        is None
    )


def test_first_weekend_monthly_uses_complete_sessions():
    sessions = [date(2026, 12, 30), date(2026, 12, 31), date(2027, 1, 4)]
    assert (
        list(runner.monthly_ready(sessions, sessions[0], date(2027, 1, 1), sessions))
        == []
    )
    assert list(
        runner.monthly_ready(sessions, sessions[0], date(2027, 1, 2), sessions)
    ) == [("2026-12", sessions[1])]


def test_unsigned_checks_input_without_forward_accrual(tmp_path, monkeypatch):
    import forward_monitor

    from forward_cb import feed

    today = date(2026, 12, 1)
    sessions = [date(2026, 11, 27), date(2026, 11, 30), today, date(2026, 12, 2)]
    monkeypatch.setattr(forward_monitor, "session_calendar", lambda *_: sessions)
    captured = []
    monkeypatch.setattr(forward_monitor, "day_report", lambda *args: None)
    monkeypatch.setattr(feed, "sync_day", lambda state, day: captured.append(day))
    monkeypatch.setattr(
        runner, "process_day", lambda *args: pytest.fail("unsigned simulation")
    )
    assert runner.execute(
        "daily",
        tmp_path,
        datetime(2026, 12, 1, 18, 5, tzinfo=runner.TZ),
        registration_fn=lambda *_: None,
        client=object(),
    ).startswith("unsigned")
    assert captured == sessions[1:3]
    assert not (tmp_path / "forward-v1/days").exists()


def test_daily_commit_is_atomic_and_repeat_cannot_duplicate_fill(tmp_path):
    out = tmp_path / "forward-v1/days/2026-12-07"

    def write_trade(folder):
        (folder / "trades.csv").write_text("day,code,lots\n2026-12-07,113001.SH,2\n")

    with pytest.raises(RuntimeError):

        def interrupted(folder):
            write_trade(folder)
            raise RuntimeError("interrupted at close")

        runner.atomic_dir(out, interrupted)
    assert not out.exists()

    def finish(folder):
        write_trade(folder)
        (folder / "meta.json").write_text("{}")

    assert runner.atomic_dir(out, finish)
    assert not runner.atomic_dir(out, lambda _: pytest.fail("duplicate execution"))
    assert len(pd.read_csv(out / "trades.csv")) == 1


def test_publish_to_bare_remote_preserves_history_on_retry(tmp_path, monkeypatch):
    upstream = tmp_path / "remote.git"
    local = tmp_path / "source"
    upstream.mkdir()
    local.mkdir()
    subprocess.run(
        ["git", "init", "-q", "--bare", "--initial-branch=main", str(upstream)],
        check=True,
    )
    g = lambda *args: publication.git(local, *args).decode().strip()
    g("init", "-q", "--initial-branch=main")
    g("config", "user.name", "Test")
    g("config", "user.email", "test@example.invalid")
    (local / "README.md").write_text("original")
    g("add", "README.md")
    g("commit", "-qm", "initial")
    g("remote", "add", "origin", str(upstream))
    g("push", "-q", "origin", "main")
    monkeypatch.setattr(publication, "ROOT", local)
    state = tmp_path / "state"
    folder = tmp_path / "report"
    folder.mkdir()
    (folder / "report.md").write_text("synthetic", encoding="utf8")
    first = publication.publish(state, folder, Path("2026-12"))
    assert publication.publish(state, folder, Path("2026-12")) == first
    assert (
        publication.git(upstream, "show", "main:runs/forward-v1/2026-12/report.md")
        == b"synthetic"
    )
    assert publication.git(upstream, "show", "main:README.md") == b"original"
    (folder / "report.md").write_text("changed", encoding="utf8")
    with pytest.raises(ValueError, match="不可覆盖"):
        publication.publish(state, folder, Path("2026-12"))


def test_calendar_cutoff_excludes_todays_intraday_input(tmp_path, monkeypatch):
    import forward_monitor

    from forward_cb import feed

    sessions = [date(2026, 11, 27), date(2026, 11, 30), date(2026, 12, 1)]
    monkeypatch.setattr(forward_monitor, "session_calendar", lambda *_: sessions)
    monkeypatch.setattr(forward_monitor, "day_report", lambda *_: None)
    collected = []
    monkeypatch.setattr(feed, "sync_day", lambda state, day: collected.append(day))
    runner.execute(
        "daily",
        tmp_path,
        datetime(2026, 12, 1, 12, tzinfo=runner.TZ),
        registration_fn=lambda *_: None,
        client=object(),
    )
    assert collected == [date(2026, 11, 30)]


def test_same_fictional_session_never_refills_booked_orders(tmp_path, monkeypatch):
    from dataclasses import replace

    from forward_cb import feed, models
    from quant_cb.config import load
    from quant_cb.demo import demo_market

    market = demo_market(load())
    market.panel["bond_over_rate"] = 0.0
    sessions = list(market.sessions.date)
    first, second = date(2019, 1, 4), date(2019, 1, 7)
    calls = []

    def bounded(state, start, asof):
        calls.append(asof)
        end = pd.Timestamp(asof)
        return replace(
            market,
            sessions=market.sessions[market.sessions <= end],
            panel=market.panel[market.panel.index.get_level_values("day") <= end],
        )

    monkeypatch.setattr(feed, "load_market", bounded)
    monkeypatch.setattr(models, "admission", lambda: {"included": False})
    record = {"revision": "synthetic"}
    assert runner.process_day(
        tmp_path,
        first,
        first,
        sessions,
        record,
        first,
        clock=lambda: datetime(2019, 1, 4, 20, tzinfo=runner.TZ),
    )
    assert runner.process_day(tmp_path, first, second, sessions, record, second)
    folder = tmp_path / "forward-v1/days" / str(second)
    byte_contract = {f.name: f.read_bytes() for f in folder.iterdir()}
    fills = pd.read_csv(folder / "trades.csv")
    accounts = pd.read_csv(folder / "accounts.csv")
    assert not accounts.stopped.any()
    assert (accounts.peak_nav >= accounts.nav).all()
    assert accounts.max_drawdown.between(0, 0.25).all()
    assert (
        len(fills) > 0
        and (pd.to_datetime(fills.signal) < pd.to_datetime(fills.day)).all()
    )
    assert not runner.process_day(tmp_path, first, second, sessions, record, second)
    assert calls == [first, second]
    assert {f.name: f.read_bytes() for f in folder.iterdir()} == byte_contract


def test_safety_threshold_is_strict_and_persistent_after_recovery():
    previous = None
    for nav, expected in ((15000, False), (14999, True), (22000, True)):
        snapshot = runner.safety_today(
            pd.DataFrame([{"account": "C1-20k", "nav": nav}]), previous
        )
        assert bool(snapshot.stopped.iloc[0]) == expected
        previous = snapshot.set_index("account")


def test_registration_uses_pushed_signature_not_local_draft(tmp_path, monkeypatch):
    local = tmp_path / "source"
    upstream = tmp_path / "remote.git"
    local.mkdir()
    upstream.mkdir()
    publication.git(upstream, "init", "--bare", "--initial-branch=main", "-q")

    def g(*args):
        return publication.git(local, *args).decode().strip()

    g("init", "--initial-branch=main", "-q")
    g("config", "user.name", "test")
    g("config", "user.email", "test@example.invalid")
    (local / "src").mkdir()
    (local / "src/module.py").write_text("frozen=1\n")
    g("add", "src")
    g("commit", "-qm", "frozen")
    base = g("rev-parse", "HEAD")
    doc = local / publication.DOCUMENT
    doc.parent.mkdir(parents=True)
    doc.write_text(f"代码提交号：`{base}`\n签署时间：\n签字：\n", encoding="utf8")
    g("add", publication.DOCUMENT)
    g("commit", "-qm", "draft")
    g("remote", "add", "origin", str(upstream))
    g("push", "-q", "origin", "main")
    monkeypatch.setattr(publication, "ROOT", local)
    monkeypatch.setattr(publication, "verify_parameters", lambda doc: None)
    monkeypatch.setattr(publication, "verified_push", lambda *_: None)
    state = tmp_path / "state"
    day = datetime(2026, 12, 4, 14, tzinfo=runner.TZ)
    doc.write_text(
        f"代码提交号：`{base}`\n签署时间：2026-12-04T12:00:00+08:00\n签字：Ian\n",
        encoding="utf8",
    )
    g("add", publication.DOCUMENT)
    g("commit", "-qm", "sign")
    assert publication.registration(state, day) is None
    g("push", "-q", "origin", "main")
    activation = publication.registration(state, day)
    assert activation["revision"] == g("rev-parse", "HEAD")
    assert activation["effective"] == day.isoformat()
    (local / "src/module.py").write_text("frozen=2\n")
    with pytest.raises(subprocess.CalledProcessError):
        publication.registration(state, day)
