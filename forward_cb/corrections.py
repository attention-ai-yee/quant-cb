"""Version a registered data/execution correction without editing original ledgers."""

import argparse
import hashlib
import json
import os
import re
import shutil
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from forward_cb import feed
from forward_cb.publication import publish, registration
from forward_cb.runner import DAY, TZ, process_day, report_corrections


def json_read(path):
    return json.loads(path.read_text(encoding="utf8"))


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf8"
    )
    tmp.replace(path)


def copy_entries(source, dest, keep=lambda name: True):
    if not source.is_dir():
        return
    dest.mkdir(parents=True, exist_ok=True)
    for item in source.iterdir():
        if not keep(item.name):
            continue
        if item.is_symlink():
            raise ValueError(f"版本输入包含符号链接 {item}")
        if item.is_dir():
            shutil.copytree(item, dest / item.name)
        else:
            shutil.copy2(item, dest / item.name)


def tree_digest(root, *, skip=()):
    """Bind every staged input and output except publication receipts and derived caches."""
    if root is None:
        return None
    if not root.is_dir() or root.is_symlink():
        raise ValueError("无效的更正目录")
    digest = hashlib.sha256()
    for f in sorted(root.rglob("*")):
        rel = f.relative_to(root)
        if f.is_symlink():
            raise ValueError("更正目录不可包含符号链接")
        if not f.is_file() or any(rel.parts[: len(s)] == s for s in skip):
            continue
        digest.update(json.dumps([rel.as_posix(), feed.file_hash(f)]).encode())
    return digest.hexdigest()


def output_digest(root):
    return tree_digest(
        root,
        skip=(
            ("revision.json",),
            ("state", "replay-cache"),
            ("state", "forward-v1", "published"),
        ),
    )


def source_digest(source):
    return {
        name: tree_digest(source / name)
        for name in (
            "forward-inputs",
            "market",
            "forward-v1/days",
            "forward-v1/months",
            "forward-v1/correction-notes",
            "forward-pit",
        )
        if (source / name).is_dir()
    }


def apply_patch_inputs(work, patches, start, first, last):
    if patches is None:
        return {}
    if not patches.is_dir() or any(
        p.name not in ("market", "forward-inputs") for p in patches.iterdir()
    ):
        raise ValueError("替换输入目录只接受 market 和 forward-inputs")
    batches = patches / "forward-inputs"
    dates = {p.name for p in batches.iterdir()} if batches.is_dir() else set()
    raw = patches / "market"
    if not dates or (raw.exists() and not {p.name for p in raw.iterdir()} <= dates):
        raise ValueError("每个更正须提供完整的逐日输入批次")
    evidence = {}
    for d in sorted(dates):
        day = date.fromisoformat(d)
        if (start != first and day < start) or day > last:
            raise ValueError("被替换输入不在声明的影响区间")
        manifest = json_read(batches / d / "manifest.json")
        if manifest["day"] != d:
            raise ValueError("输入批次日期不符")
        evidence[d] = {
            "old": feed.file_hash(work / "forward-inputs" / d / "manifest.json"),
            "new": feed.file_hash(batches / d / "manifest.json"),
        }
        if not manifest["files"] or {
            p.name for p in (batches / d).glob("*.parquet")
        } != set(manifest["files"]):
            raise ValueError("更正输入与清单不一致")
        for name, digest in manifest["files"].items():
            if Path(name).name != name or feed.file_hash(batches / d / name) != digest:
                raise ValueError("更正输入哈希不符")
        for kind in ("market", "forward-inputs"):
            replacement = patches / kind / d
            if not replacement.exists():
                continue
            if any(p.is_symlink() for p in [replacement, *replacement.rglob("*")]):
                raise ValueError("更正输入不可使用符号链接")
            target = work / kind / d
            # Only remove the newly created revision's private copy.
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(replacement, target)
        raw_inputs = [
            ("cb_daily.csv", "quotes_sha256"),
            ("notices.json", "notices_sha256"),
        ]
        if "notice_observations_sha256" in manifest:
            raw_inputs.append(
                ("notice-observations.json", "notice_observations_sha256")
            )
        for raw_file, key in raw_inputs:
            if feed.file_hash(work / "market" / d / raw_file) != manifest[key]:
                raise ValueError(f"{d} 更正批次与归档行情/公告不符")
    return evidence


def version(
    state,
    revision,
    start,
    code,
    reason,
    patches,
    sessions,
    record,
    now,
    *,
    compute=process_day,
    publisher=publish,
    require_identical_ledgers=False,
):
    """Caller holds the same process lock as daily jobs; old versions remain readable."""
    from forward_cb.monthly import render_month

    if (
        not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", revision)
        or not reason.strip()
    ):
        raise ValueError("须指定稳定的更正编号及原因")
    canon = state / "forward-v1"
    active = canon / "active.json"
    previous = (
        json_read(active) if active.is_file() else {"id": None, "code": record["base"]}
    )
    root = canon / "corrections" / revision
    if previous["id"] == revision:
        raise ValueError("这个更正编号已启用")
    source = (
        canon / "corrections" / previous["id"] / "state" if previous["id"] else state
    )
    sealed = sorted(
        p for p in (source / "forward-v1/days").glob("*") if (p / "meta.json").exists()
    )
    if not sealed:
        raise ValueError("尚无前向交易日账本可更正")
    first, last = (date.fromisoformat(p.name) for p in (sealed[0], sealed[-1]))
    dates = [s for s in sessions if first <= s <= last]
    if [p.name for p in sealed] != list(map(str, dates)) or start not in dates:
        raise ValueError("原始日账不完整或起始日无账本")
    if patches is None and previous["code"] == code:
        raise ValueError("须指定更正的数据批次或新的执行修复版本")
    base_meta = {
        "id": revision,
        "code": code,
        "parent": previous["id"],
        "reason": reason,
        "start": str(start),
        "through": str(last),
        "registration": record["revision"],
        "patch_sha256": tree_digest(patches),
        "source_sha256": source_digest(source),
        "parent_code": previous["code"],
        "require_identical_ledgers": bool(require_identical_ledgers),
    }
    root.parent.mkdir(exist_ok=True, parents=True)
    if not root.exists():
        with TemporaryDirectory(dir=root.parent) as tmp:
            job = Path(tmp) / "revision"
            work = job / "state"
            for folder in ("forward-inputs", "market", "reports"):
                copy_entries(source / folder, work / folder)
            copy_entries(
                source / "forward-pit",
                work / "forward-pit",
                lambda name: name[:10] < str(start),
            )
            source_books = source / "forward-v1"
            books = work / "forward-v1"
            trail = books / "correction-notes"
            copy_entries(source_books / "correction-notes", trail)
            correction = {**base_meta, "corrected_at": now.isoformat()}
            write(trail / (revision + ".json"), correction)
            (job / "correction.md").write_text(
                f"# 更正 {revision}\n\n{reason}\n\n影响区间 {start} 至 {last}，修复代码 `{code}`。\n",
                encoding="utf8",
            )
            copy_entries(
                source_books / "days", books / "days", lambda name: name < str(start)
            )
            for folder in ("months", "published"):
                copy_entries(
                    source_books / folder,
                    books / folder,
                    lambda name: name[:7] < str(start)[:7],
                )
            inputs = apply_patch_inputs(work, patches, start, first, last)
            for d in dates:
                if d >= start:
                    options = {}
                    if compute is process_day and require_identical_ledgers:
                        options["layout"] = source_books / "days" / str(d)
                    compute(work, first, d, sessions, record, now.date(), **options)
                    if require_identical_ledgers:
                        old_day = source_books / "days" / str(d)
                        new_day = books / "days" / str(d)
                        old_files = {
                            p.name: feed.file_hash(p) for p in old_day.glob("*.csv")
                        }
                        new_files = {
                            p.name: feed.file_hash(p) for p in new_day.glob("*.csv")
                        }
                        if not old_files or old_files != new_files:
                            raise ValueError(f"{d} 更正改变了封存的 CSV，未启用")
                    original = json_read(source_books / "days" / str(d) / "meta.json")
                    corrected = books / "days" / str(d) / "meta.json"
                    meta = json_read(corrected)
                    # Audit timeliness against the original run and record the amendment separately.
                    meta.update(
                        recorded_at=original["recorded_at"],
                        recovered=original["recovered"],
                        corrected_at=now.isoformat(),
                        correction=revision,
                    )
                    write(corrected, meta)
            amended = []
            for old in sorted((source_books / "months").glob("*")):
                if old.name < str(start)[:7]:
                    continue
                new = books / "months" / old.name
                new.mkdir(parents=True)
                end = date.fromisoformat(json_read(old / "meta.json")["through"])
                render_month(work, first, end, new)
                write(
                    new / "meta.json",
                    {
                        **base_meta,
                        "first": str(first),
                        "through": str(end),
                        "inputs": inputs,
                    },
                )
                report_corrections(work, old.name, new)
                amended.append(old.name)
            if tree_digest(patches) != base_meta["patch_sha256"]:
                raise ValueError("更正输入在处理期间发生变化")
            write(
                job / "revision.json",
                {
                    **base_meta,
                    "input_manifests": inputs,
                    "months": amended,
                    "output_sha256": output_digest(job),
                },
            )
            job.rename(root)
    manifest = json_read(root / "revision.json")
    if any(k not in manifest or manifest[k] != v for k, v in base_meta.items()):
        raise ValueError("该更正编号已有不同的登记，禁止覆盖")
    if manifest["output_sha256"] != output_digest(root):
        raise ValueError("已暂存的更正输出发生变化，禁止启用")
    books = root / "state/forward-v1"
    for key in manifest["months"]:
        mark = books / "published" / (key + ".json")
        if not mark.exists():
            # Preserve an original whose first publication previously failed.
            if not (source / "forward-v1/published" / (key + ".json")).is_file():
                publisher(state, source / "forward-v1/months" / key, Path(key))
            commit = publisher(
                state, books / "months" / key, Path(key) / "corrections" / revision
            )
            write(mark, {"commit": commit, "correction": revision})
    if (
        manifest["output_sha256"] != output_digest(root)
        or base_meta["source_sha256"] != source_digest(source)
        or base_meta["patch_sha256"] != tree_digest(patches)
    ):
        raise ValueError("启用前更正资料发生变化")
    write(active, {"id": revision, "code": code, "activated": now.isoformat()})
    return manifest


def main():
    import fcntl

    import forward_monitor as monitor

    from quant_cb.config import load
    from forward_cb.continuity import Provider

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--id", required=True)
    parser.add_argument("--from", dest="start", type=date.fromisoformat, required=True)
    parser.add_argument("--reason", required=True)
    parser.add_argument(
        "--code", required=True, help="complete deployed and pushed repair commit"
    )
    parser.add_argument("--inputs", type=Path)
    parser.add_argument("--require-identical-ledgers", action="store_true")
    args = parser.parse_args()
    state = Path(os.getenv("QUANT_CB_STATE", "/var/lib/quant-cb"))
    if not (state / "forward-v1/registration.json").is_file():
        raise SystemExit("尚无已签署运行记录")
    with (state / "forward-v1/.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        now = datetime.now(TZ)
        record = registration(state, now, repair=args.code)
        if not record:
            raise ValueError("更正须有已签署的前向登记")
        dates = monitor.session_calendar(
            Provider(state), load().backtest.holdout_end, now.date() + 14 * DAY
        )
        result = version(
            state,
            args.id,
            args.start,
            args.code,
            args.reason,
            args.inputs,
            dates,
            record,
            now,
            require_identical_ledgers=args.require_identical_ledgers,
        )
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
