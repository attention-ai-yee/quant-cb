#!/usr/bin/env python3
"""Run the frozen daily entry point; map its exact late-valuation error to EX_TEMPFAIL."""

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
from datetime import date
from pathlib import Path

PENDING = Path("/var/lib/quant-cb-valuation-wait")
WAIT = re.compile(
    r"ALERT quant-cb forward daily: ValueError: ([0-9]{4})([0-9]{2})([0-9]{2}) "
    r"日终估值尚未发布，保留原始行情并等待重试"
)
REVISION = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def pending_date(last_line):
    match = WAIT.fullmatch(last_line.rstrip(b"\r\n").decode("utf-8", errors="replace"))
    if match:
        try:
            return date(*map(int, match.groups()))
        except ValueError:
            return None
    return None


def mark_pending(directory, day):
    directory.mkdir(mode=0o750, parents=True, exist_ok=True)
    marker = directory / f"{day}.pending"
    try:
        with marker.open("xb"):
            pass
    except FileExistsError:
        if marker.is_symlink() or not marker.is_file():
            raise


def active_state(state):
    root = state / "forward-v1"
    pointer = root / "active.json"
    if not pointer.is_file():
        return state
    revision = json.loads(pointer.read_text(encoding="utf-8"))["id"]
    if not isinstance(revision, str) or not REVISION.fullmatch(revision):
        raise ValueError("active.json 包含无效更正编号")
    active = root / "corrections" / revision / "state"
    if not active.is_dir():
        raise ValueError("活动更正状态目录缺失")
    return active


def sealed(state, day):
    batch = state / "forward-inputs" / day
    manifest = batch / "manifest.json"
    if not manifest.is_file():
        return False
    record = json.loads(manifest.read_text(encoding="utf-8"))
    files = record["files"]
    if record["day"] != day or not isinstance(files, dict) or "cb_daily.parquet" not in files:
        raise ValueError(f"{day} 日批次清单不完整")
    actual = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in batch.glob("*.parquet")
    }
    if actual != files:
        raise ValueError(f"{day} 日批次文件校验失败")
    return True


def cleanup(state, directory, error):
    for marker in sorted(directory.glob("*.pending")):
        try:
            if (not marker.is_symlink() and marker.is_file()
                    and DAY.fullmatch(marker.stem) and sealed(state, marker.stem)):
                marker.unlink(missing_ok=True)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            print(f"估值等待标记保留 {marker.name}：{exc}", file=error, flush=True)


def run(command, state, directory, output, error):
    last = b""
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env) as child:
        for line in child.stdout:
            output.write(line)
            output.flush()
            last = line
        result = child.wait()
    if result == 1:
        day = pending_date(last)
        if day:
            try:
                mark_pending(directory, day)
            except OSError as exc:
                print(f"创建估值等待标记失败：{exc}", file=error, flush=True)
            else:
                return 75
    elif result == 0:
        try:
            cleanup(active_state(state), directory, error)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            print(f"估值等待标记清理失败：{exc}", file=error, flush=True)
    return result


if __name__ == "__main__":
    status = run(
        [sys.executable, "-m", "forward_cb.runner", "daily"],
        Path(os.environ.get("QUANT_CB_STATE", "/var/lib/quant-cb")),
        PENDING,
        sys.stdout.buffer,
        sys.stderr,
    )
    if status < 0 and os.name == "posix":
        # Preserve WIFSIGNALED for systemd instead of converting -SIG to an exit code.
        sig = -status
        if sig not in (signal.SIGKILL, signal.SIGSTOP):
            signal.signal(sig, signal.SIG_DFL)
        os.kill(os.getpid(), sig)
    sys.exit(status)
