"""Socket-activated, append-only monthly publisher. Run only as its systemd service."""

import base64
import fcntl
import json
import re
import subprocess
import sys
from pathlib import Path

STATE = Path("/var/lib/quant-cb-publisher")
REPO = STATE / "objects.git"
ORIGIN = "https://github.com/attention-ai-yee/quant-cb.git"
TIP = "refs/remotes/origin/main"
MAIN = "refs/heads/main"
LIMIT = 32 * 1024 * 1024
MONTH = re.compile(
    r"20\d\d-(?:0[1-9]|1[0-2])(?:/corrections/[A-Za-z0-9][A-Za-z0-9_-]{0,63})?"
)
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}\.(?:md|csv|json|png)")


def git(*args, payload=None):
    # Receive only file bytes from the account worker. Both the repository
    # config and the object store passed to privileged git are root-owned.
    return subprocess.run(
        ["/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-C", str(REPO), *args],
        input=payload,
        capture_output=True,
        check=True,
        timeout=120,
        env={
            "HOME": "/root",
            "PATH": "/usr/bin:/bin",
            "GIT_TERMINAL_PROMPT": "0",
            **{
                f"GIT_{role}_{key}": value
                for role in ("AUTHOR", "COMMITTER")
                for key, value in (
                    ("NAME", "quant-cb forward"),
                    ("EMAIL", "forward@quant-cb.invalid"),
                )
            },
        },
    ).stdout


def validate(msg):
    if (
        not isinstance(msg, dict)
        or set(msg) != {"month", "files"}
        or not MONTH.fullmatch(msg["month"])
    ):
        raise ValueError("Invalid monthly archive destination")
    values = msg["files"]
    if (
        not isinstance(values, dict)
        or not 1 <= len(values) <= 64
        or "report.md" not in values
    ):
        raise ValueError("Missing monthly report or invalid file count")
    files = {}
    for name, encoded in values.items():
        if not NAME.fullmatch(name) or not isinstance(encoded, str):
            raise ValueError("Invalid monthly report file")
        content = base64.b64decode(encoded, validate=True)
        if name.endswith(".png"):
            if not content.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError("Invalid PNG file")
        else:
            content.decode("utf-8-sig")
        files[f"runs/forward-v1/{msg['month']}/{name}"] = content
    return files


def publish(msg):
    probe = msg == {"probe": True}
    files = {} if probe else validate(msg)
    REPO.mkdir(parents=True, exist_ok=True)
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not (REPO / "HEAD").is_file():
            git("init", "--bare", "-q")
            alternate = Path("/opt/quant-cb/project/.git/objects")
            if alternate.is_dir() and alternate.stat().st_uid == 0:
                (REPO / "objects/info/alternates").write_text(str(alternate) + "\n")
        git("fetch", "--quiet", "--no-tags", ORIGIN, f"+{MAIN}:{TIP}")
        tip = git("rev-parse", TIP).decode().strip()
        if probe:
            git("push", "--dry-run", ORIGIN, f"{tip}:{MAIN}")
            return tip
        doc = git("show", f"{tip}:docs/forward/prereg-forward-v1.md").decode("utf8")
        if not re.search(
            r"^签字[：:]\s*Ian[ \t]*$", doc.replace("\r\n", "\n"), re.MULTILINE
        ):
            raise ValueError("Forward registration is unsigned")
        git("read-tree", tip)
        for name, content in files.items():
            blob = git("hash-object", "-w", "--stdin", payload=content).decode().strip()
            old = git("ls-tree", tip, "--", name)
            if old and old.split(b"\t", 1)[0] != f"100644 blob {blob}".encode():
                raise ValueError("An existing monthly artifact must be preserved")
            git("update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
        tree = git("write-tree").decode().strip()
        delta = git("diff-tree", "-r", "--no-renames", "--name-only", "-z", tip, tree)
        changed = {p.decode() for p in delta.split(b"\0") if p}
        if not changed:
            return tip
        if not changed <= files.keys():
            raise ValueError("Archive would change files outside its destination")
        commit = (
            git(
                "commit-tree",
                tree,
                "-p",
                tip,
                "-m",
                f"Archive forward simulation {msg['month']}",
            )
            .decode()
            .strip()
        )
        git("push", ORIGIN, f"{commit}:{MAIN}")
        return commit


if __name__ == "__main__":
    try:
        raw = sys.stdin.buffer.read(LIMIT + 1)
        if len(raw) > LIMIT:
            raise ValueError("Monthly archive exceeds transfer size limit")
        response = {"commit": publish(json.loads(raw))}
    except (OSError, TypeError, ValueError, subprocess.SubprocessError) as error:
        # Never forward git/transport output, which may contain credential information.
        reason = str(error) if type(error) is ValueError else type(error).__name__
        response = {"error": reason}
    print(json.dumps(response), flush=True)
