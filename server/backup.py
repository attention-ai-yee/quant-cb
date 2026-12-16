"""Pull a verifiable operational snapshot over SSH. Restore only to a new directory."""

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

ROOTS = (
    "quant-cb",
    "quant-cb-incidents",
    "quant-cb-result-notifications",
    "quant-cb-provider-health",
    "quant-cb-public-quotes",
    "quant-cb-notice-backup",
    "quant-cb-valuation-wait",
    "quant-cb-observations",
    "quant-cb-reserve",
    "quant-cb-position-watch",
)
HISTORY = Path("data/window_audit/quant_cb.duckdb")
SKIP = {"numba-cache", "publisher.git", "replay-cache", ".git", "__pycache__"}
RECEIPT = "backup.json"


def digest(file):
    with file.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def inventory(base):
    for name in ROOTS:
        folder = base / name
        if folder.is_symlink():
            raise ValueError("snapshot root is a symlink")
        if not folder.exists():
            continue
        for directory, dirs, files in os.walk(folder):
            parent = Path(directory)
            dirs[:] = [d for d in dirs if d not in SKIP and not d.startswith("tmp")]
            if any((parent / d).is_symlink() for d in dirs):
                raise ValueError("snapshot contains symlinks")
            for filename in sorted(files):
                if filename.endswith(
                    (".lock", ".tmp", ".sqlite-wal", ".sqlite-shm", ".sqlite-journal")
                ):
                    continue
                p = parent / filename
                if (
                    p.is_symlink()
                    or not p.is_file()
                    or filename.endswith((".env", ".pem", ".key"))
                ):
                    raise ValueError("unexpected file in operational state")
                yield p.relative_to(base)


def copy_state(base, staged):
    files = {}
    for rel in inventory(base):
        src = base / rel
        target = staged / rel
        target.parent.mkdir(exist_ok=True, parents=True)
        if src.suffix == ".sqlite":
            with (
                closing(sqlite3.connect(src.as_uri() + "?mode=ro", uri=True)) as db,
                closing(sqlite3.connect(target)) as dest,
            ):
                db.backup(dest)
        else:
            shutil.copyfile(src, target)
        files[rel.as_posix()] = digest(target)
    return files


def stream_snapshot():
    import fcntl

    base = Path("/var/lib")
    history = digest(HISTORY)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    with TemporaryDirectory() as tmp:
        staged = Path(tmp)
        with (base / "quant-cb/forward-v1/.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            files = copy_state(base, staged)
            manifest = dict(
                version=1,
                utc=datetime.now(timezone.utc).isoformat(),
                code=commit,
                history=history,
                files=files,
            )
        (staged / RECEIPT).write_text(
            json.dumps(manifest, sort_keys=True), encoding="utf8"
        )
        with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as archive:
            for name in [RECEIPT, *sorted(files)]:
                archive.add(staged / name, arcname=name, recursive=False)


def restore(archive, target, history=HISTORY):
    if target.exists():
        raise FileExistsError("restore must use a new directory")
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as tmp:
        work = Path(tmp) / "restored"
        work.mkdir()
        with tarfile.open(archive, "r:gz") as tar:
            expected = None
            for item in tar:
                path = PurePosixPath(item.name)
                if (
                    not item.isfile()
                    or path.is_absolute()
                    or ".." in path.parts
                    or "\\" in item.name
                    or ":" in item.name
                    or path.as_posix() != item.name
                ):
                    raise ValueError("unsafe archive entry")
                if expected is None:
                    if item.name != RECEIPT:
                        raise ValueError("missing snapshot receipt")
                    receipt = tar.extractfile(item).read()
                    meta = json.loads(receipt)
                    if meta["version"] != 1 or meta["history"] != digest(history):
                        raise ValueError("history database differs from snapshot")
                    (work / RECEIPT).write_bytes(receipt)
                    expected = dict(meta["files"])
                    if (
                        not expected
                        or "quant-cb/forward-v1/registration.json" not in expected
                    ):
                        raise ValueError("incomplete snapshot")
                    continue
                if path.parts[0] not in ROOTS or item.name not in expected:
                    raise ValueError("unexpected or repeated snapshot entry")
                dest = work / item.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                with dest.open("xb") as f:
                    shutil.copyfileobj(tar.extractfile(item), f)
                if digest(dest) != expected.pop(item.name):
                    raise ValueError("snapshot hash mismatch")
                if dest.suffix == ".sqlite":
                    with closing(
                        sqlite3.connect(dest.as_uri() + "?mode=ro", uri=True)
                    ) as db:
                        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                            raise ValueError("invalid SQLite snapshot")
        if expected is None or expected:
            raise ValueError("truncated snapshot")
        work.rename(target)
    return meta


def pull(host, folder):
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.@-]*", host):
        raise ValueError("use a configured SSH host")
    folder.mkdir(parents=True, exist_ok=True)
    baseline = folder / (digest(HISTORY) + ".duckdb")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    with TemporaryDirectory(dir=folder) as tmp:
        if not baseline.exists():
            staged = Path(tmp) / "frozen.duckdb"
            shutil.copyfile(HISTORY, staged)
            if digest(staged) != baseline.stem:
                raise ValueError("local frozen history changed during backup")
            staged.rename(baseline)
        file = Path(tmp) / "state.tar.gz"
        with file.open("xb") as out:
            subprocess.run(
                [
                    "ssh",
                    "-T",
                    "-o",
                    "PubkeyAuthentication=yes",
                    "-o",
                    "PreferredAuthentications=publickey",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "StrictHostKeyChecking=yes",
                    "-o",
                    "ConnectTimeout=10",
                    host,
                    "cd /opt/quant-cb/project && /opt/quant-cb/venv/bin/python -I -B - stream",
                ],
                input=Path(__file__).read_bytes(),
                stdout=out,
                check=True,
                timeout=900,
            )
        meta = restore(file, Path(tmp).resolve() / "drill", history=baseline)
        dest = folder / (stamp + ".tar.gz")
        file.rename(dest)
        dest.with_suffix(".sha256").write_text(digest(dest) + "\n", encoding="ascii")
        print(dest, "verified restore", len(meta["files"]), "files", meta["code"])


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    sub = cli.add_subparsers(dest="action", required=True)
    sub.add_parser("stream")
    p = sub.add_parser("pull")
    p.add_argument("--host", default="aliyun")
    p.add_argument("--folder", type=Path, default=Path("data/offsite"))
    r = sub.add_parser("restore")
    r.add_argument("archive", type=Path)
    r.add_argument("target", type=Path)
    r.add_argument("--history", type=Path, default=HISTORY)
    args = cli.parse_args()
    if args.action == "stream":
        stream_snapshot()
    elif args.action == "pull":
        pull(args.host, args.folder)
    else:
        if (
            digest(args.archive)
            != args.archive.with_suffix(".sha256").read_text("ascii").strip()
        ):
            raise ValueError("archive digest mismatch")
        meta = restore(args.archive, args.target.resolve(), history=args.history)
        print("verified restore", len(meta["files"]), "files", meta["code"])
