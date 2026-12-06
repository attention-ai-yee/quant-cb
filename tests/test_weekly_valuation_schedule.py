import json

from server.continuity.weekly_ready import check


def test_weekly_waits_for_all_pending_daily_inputs(tmp_path):
    pending = tmp_path / "wait"
    pending.mkdir()
    deferred = pending / "weekly-deferred"
    assert check(tmp_path, pending) == 0
    assert not deferred.exists()

    days = ("2026-12-03", "2026-12-04")
    for day in days:
        (pending / f"{day}.pending").touch()
    for day in days:
        assert check(tmp_path, pending) == 1
        assert deferred.is_file()
        batch = tmp_path / "forward-inputs" / day
        batch.mkdir(parents=True)
        (batch / "manifest.json").touch()

    assert check(tmp_path, pending) == 0
    assert deferred.exists()  # The weekly service clears it after a successful run.


def test_weekly_uses_active_corrected_input(tmp_path):
    pending = tmp_path / "wait"
    pending.mkdir()
    (pending / "2026-12-04.pending").touch()
    original = tmp_path / "forward-inputs/2026-12-04"
    original.mkdir(parents=True)
    (original / "manifest.json").touch()
    forward = tmp_path / "forward-v1"
    replacement = forward / "corrections/fix1/state/forward-inputs/2026-12-04"
    replacement.mkdir(parents=True)
    (forward / "active.json").write_text(json.dumps({"id": "fix1"}))
    assert check(tmp_path, pending) == 1
    (replacement / "manifest.json").touch()
    assert check(tmp_path, pending) == 0
