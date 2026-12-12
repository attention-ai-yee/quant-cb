"""Read the already sealed, active book. No strategy replay, provider access or publication."""

import csv
import hashlib
import json
from datetime import date
from pathlib import Path

from forward_cb.state import active_state

ACCOUNTS = tuple(
    f"{kind}-{cap}k"
    for cap in (20, 40)
    for kind in ("C1", "C1-W", "C2", "C3", "B1", "B2")
)


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def records(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        return list(csv.DictReader(source))


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def independent_output(canonical, directory):
    root = Path(canonical).resolve()
    dest = Path(directory).resolve()
    if dest.is_relative_to(root):
        raise ValueError("观察输出不得写入正式账本根目录或其子目录")
    return dest


def sealed_days(root, through=None, start=None):
    if not root.is_dir():
        raise ValueError("找不到封存日账目录")
    result = []
    for p in sorted(root.glob("????-??-??")):
        if (start and p.name < str(start)) or (through and p.name > str(through)):
            continue
        date.fromisoformat(p.name)
        if not (p / "meta.json").is_file() or p.is_symlink():
            raise ValueError(f"{p.name} 缺少日账凭证或目录不正确")
        result.append(p.name)
    return result


class Books:
    def __init__(self, canonical, through=None, *, start=None):
        self.canonical = Path(canonical)
        self.state = active_state(self.canonical)
        self.root = self.state / "forward-v1/days"
        self.revision = (
            self.state.parent.name if self.state != self.canonical else "original"
        )
        self.days = sealed_days(self.root, through, start)
        if not self.days:
            raise ValueError("找不到封存的前向日账")
        self.meta = {}
        self.inputs = {}
        previous = None
        first = None
        for day in self.days:
            date.fromisoformat(day)
            folder = self.root / day
            meta = read(folder / "meta.json")
            manifest = self.state / "forward-inputs" / day / "manifest.json"
            info = read(manifest)
            if first is None:
                first = meta["first"]
            if (
                meta["day"] != day
                or meta["first"] != first
                or (not start and first != self.days[0])
                or first > self.days[0]
                or (start and not previous and info["previous"] >= str(start))
                or info["day"] != day
                or (previous and info["previous"] != previous)
            ):
                raise ValueError(f"{day} 归因输入出现缺日或日期错位")
            hashes = {p.name: sha(p) for p in folder.iterdir() if p.name != "meta.json"}
            if not hashes or meta.get("hashes") != hashes:
                raise ValueError(f"{day} 封存日账摘要不符")
            self.inputs[day] = dict(
                hashes,
                meta=sha(folder / "meta.json"),
                manifest=sha(manifest),
                pit=sha(self.state / "forward-pit" / (day + ".parquet")),
            )
            self.meta[day] = meta
            previous = day
        if through and self.days[-1] != str(through):
            raise ValueError("指定的截止日没有封存日账")

    def fingerprint(self, through):
        return hashlib.sha256(
            json.dumps(
                {d: v for d, v in self.inputs.items() if d <= through}, sort_keys=True
            ).encode()
        ).hexdigest()

    def folder(self, day):
        if day not in self.meta:
            raise ValueError(f"超出封存日历 {day}")
        return self.root / day

    def panel(self, day, columns=None):
        import pandas as pd

        self.folder(day)
        path = self.state / "forward-pit" / (day + ".parquet")
        panel = pd.read_parquet(path, columns=columns)
        if (
            panel.empty
            or not panel.index.is_unique
            or not (panel.index.get_level_values("day") == pd.Timestamp(day)).all()
        ):
            raise ValueError(f"{day} 截面不完整或错位")
        return panel.droplevel("day")

    def accounts(self, day):
        rows = records(self.folder(day) / "accounts.csv")
        if (
            any(r.get("day", day) != day for r in rows)
            or len(rows) != len(ACCOUNTS)
            or {r["account"] for r in rows} != set(ACCOUNTS)
        ):
            raise ValueError(f"{day} 账户集合不完整")
        return {r["account"]: r for r in rows}

    def filter(self, day):
        """Reconstruct only the registered bottom-30% flag from the actual stored scores."""
        folder = self.folder(day)
        ranks = folder / "feature-ranks.json"
        if ranks.is_file():
            eligible = set(read(ranks))
        elif (folder / "weekly_snapshot.csv").is_file():
            eligible = {r["code"] for r in records(folder / "weekly_snapshot.csv")}
        else:
            raise ValueError(f"{day} 没有可复核的模型合格池")
        scores = records(folder / "model_scores.csv")
        mapping = {r["code"]: float(r["prediction"]) for r in scores}
        if (
            any(r["day"] != day for r in scores)
            or len(scores) != len(mapping)
            or not eligible <= mapping.keys()
        ):
            raise ValueError(f"{day} 缺少合格券打分或重复记录")
        import math

        if not all(math.isfinite(mapping[c]) for c in eligible):
            raise ValueError(f"{day} 出现无效模型分")
        ordered = sorted(eligible, key=lambda c: (mapping[c], c))
        return set(ordered[: len(ordered) * 30 // 100]), len(ordered)
