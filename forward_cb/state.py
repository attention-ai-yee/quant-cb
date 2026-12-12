"""The canonical root stores the signature and lock. Resolve its active books once per operation."""

import json
import re
from pathlib import Path


def active_state(state):
    canonical = Path(state)
    root = canonical / "forward-v1"
    pointer = root / "active.json"
    if not pointer.exists():
        return canonical
    revision = json.loads(pointer.read_text(encoding="utf8"))["id"]
    if not isinstance(revision, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", revision
    ):
        raise ValueError("active.json 包含无效更正编号")
    active = root / "corrections" / revision / "state"
    if (
        not active.is_dir()
        or active.resolve() != root.resolve() / "corrections" / revision / "state"
    ):
        raise ValueError("活动更正状态目录缺失或指向其他位置")
    return active
