"""Observe CNINFO in overlapping close-to-close windows and archive first sightings."""

import hashlib
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from scripts.public_notices import ENDPOINT, collect

TZ = ZoneInfo("Asia/Shanghai")
EVIDENCE = "notice-observations.json"


def identity(item):
    return str(item["id"]), str(item["issuer"])


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def observe(state, previous, day, *, query=collect, observed=None):
    """Return only newly released notices. The original daily audit remains immutable."""
    market = Path(state) / "market"
    current = market / str(day)
    out = current / EVIDENCE
    original = current / "notices.json"
    raw_hash = hashlib.sha256(original.read_bytes()).hexdigest()
    if out.is_file():
        archive = read(out)
        if (archive["previous"], archive["day"], archive["raw_sha256"]) != (
            str(previous),
            str(day),
            raw_hash,
        ):
            raise ValueError("公告采集窗口或原始文件发生变更")
        return [r["notice"] for r in archive["released"]], out

    seen, candidates = set(), {}
    prior = market / str(previous)
    if (prior / EVIDENCE).is_file():
        last = read(prior / EVIDENCE)
        seen = {tuple(row) for row in last["identities"]}
        candidates = {identity(r["notice"]): r for r in last["pending"]}
    elif (Path(state) / "forward-inputs" / str(previous) / "manifest.json").is_file():
        # Bridge an input batch created by the earlier monitor.
        seen = {identity(r) for r in read(prior / "notices.json")}

    window = query("bond_category", previous, day)
    observed = observed or datetime.now(TZ)
    recorded = datetime.fromisoformat(read(current / "summary.json")["collected"])
    if recorded.tzinfo is None or observed.tzinfo is None or recorded > observed:
        raise ValueError("公告采集时间缺少时区或晚于本次观察")
    # The archived original query can prove an earlier observation during catch-up.
    items = read(original)
    active_ids = {identity(r) for r in [*items, *window]}
    for records, time, source in (
        (items, recorded, "daily-index"),
        (window, observed, "overlap-index"),
    ):
        for item in records:
            key = identity(item)
            pub = datetime.fromtimestamp(item["time"] / 1000, TZ)
            if key in candidates:
                old = candidates[key]["notice"]
                if any(
                    old[field] != item[field] for field in ("time", "title", "path")
                ):
                    raise ValueError(f"公告内容出现版本差异 {key}")
            elif key not in seen:
                candidates[key] = {
                    "notice": item,
                    "first_seen": time.isoformat(),
                    "source": source,
                    "public_time": pub.isoformat(),
                }
    released, pending = [], []
    for key, row in sorted(candidates.items()):
        visible = max(
            datetime.fromisoformat(row[k]).astimezone(TZ).date()
            for k in ("first_seen", "public_time")
        )
        (released if visible <= day else pending).append(row)
    # Keep pending identities through a delayed weekend or multi-session catch-up.
    archive = {
        "previous": str(previous),
        "day": str(day),
        "source_url": ENDPOINT,
        "query": "bond_category",
        "overlap_observed_at": observed.isoformat(),
        "raw_sha256": raw_hash,
        "identities": sorted(active_ids | set(candidates)),
        "window_count": len(window),
        "released": released,
        "pending": pending,
    }
    tmp = out.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(archive, ensure_ascii=False, indent=2) + "\n", encoding="utf8"
    )
    tmp.replace(out)
    return [r["notice"] for r in released], out
