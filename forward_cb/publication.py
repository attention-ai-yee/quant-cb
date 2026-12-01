"""Read pushed registrations and publish only generated monthly artifacts."""

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
DOCUMENT = "docs/forward/prereg-forward-v1.md"
TIP = "refs/remotes/origin/main"
FREEZE = [
    "src",
    "config",
    "forward_cb",
    "scripts",
    "ops",
    "pyproject.toml",
    "docs/forward/design.md",
    "artifacts/forward/c3",
    "runs/v2-ic",
]


def git(repo, *args, payload=None, env=None):
    opts = {"GIT_TERMINAL_PROMPT": "0", **(env or {})}
    if token := os.getenv("FORWARD_GITHUB_TOKEN"):
        auth = base64.b64encode(("x-access-token:" + token).encode()).decode()
        opts.update(
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0="http.https://github.com/.extraHeader",
            GIT_CONFIG_VALUE_0="Authorization: Basic " + auth,
        )
    cmd = ["git", "-c", f"safe.directory={repo.as_posix()}", "-C", str(repo), *args]
    return subprocess.run(
        cmd,
        input=payload,
        capture_output=True,
        check=True,
        env={**os.environ, **opts},
        timeout=180,
    ).stdout


def refresh_repo(state):
    repo = state / "forward-v1" / "publisher.git"
    repo.mkdir(parents=True, exist_ok=True)
    if not (repo / "HEAD").is_file():
        git(repo, "init", "--bare", "-q")
    if not (repo / "objects/info/alternates").exists():
        objects = Path(
            git(ROOT, "rev-parse", "--path-format=absolute", "--git-path", "objects")
            .decode()
            .strip()
        )
        (repo / "objects/info/alternates").write_text(
            objects.as_posix() + "\n", encoding="utf8"
        )
    if "origin" not in git(repo, "remote").decode().splitlines():
        git(
            repo,
            "remote",
            "add",
            "origin",
            git(ROOT, "remote", "get-url", "origin").decode().strip(),
        )
    git(repo, "fetch", "--quiet", "--no-tags", "origin", f"refs/heads/main:{TIP}")
    return repo


def verified_push(repo, revision):
    url = git(repo, "remote", "get-url", "origin").decode().strip().removesuffix(".git")
    match = re.fullmatch(
        r"(?:https://github\.com/|git@github\.com:)([\w.-]+/[\w.-]+)", url
    )
    if not match:
        return None
    token = os.getenv("FORWARD_GITHUB_TOKEN")
    headers = {"Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        response = requests.get(
            "https://api.github.com/repos/" + match[1] + "/activity",
            headers=headers,
            params={"ref": "refs/heads/main", "per_page": 100},
            timeout=12,
        )
        response.raise_for_status()
        for activity in response.json():
            if activity.get("ref") != "refs/heads/main":
                continue
            after, before = activity.get("after", ""), activity.get("before", "")
            if not all(re.fullmatch(r"[0-9a-f]{40}", x) for x in (after, before)):
                continue
            try:
                git(repo, "merge-base", "--is-ancestor", revision, after)
            except subprocess.CalledProcessError:
                continue
            try:
                git(repo, "merge-base", "--is-ancestor", revision, before)
            except subprocess.CalledProcessError as exc:
                if exc.returncode == 1:
                    stamp = activity.get("timestamp") or activity.get("pushed_at")
                    if stamp:
                        return datetime.fromisoformat(stamp)
    except (requests.RequestException, ValueError, KeyError, TypeError):
        pass
    return None


def field(doc, label, *, required=True):
    lines = re.findall(r"^" + re.escape(label) + r"[：:][ \t]*(.*)$", doc, re.MULTILINE)
    if len(lines) != 1:
        raise ValueError(f"预注册字段缺失或不唯一 {label}")
    value = lines[0].strip().strip("`")
    if required and not value:
        raise ValueError(f"预注册字段为空 {label}")
    return value


def verify_parameters(doc):
    from forward_rules import spec_digest

    from forward_cb import feed, models
    from quant_cb.config import load
    from quant_cb.store import Store

    cfg = load()
    included = models.admission()["included"]
    for kind in ["C1", "C1-W", "C2", "C3"] if included else ["C1", "C1-W", "C2"]:
        for capital in (20_000, 40_000):
            label = f"{kind}-{capital // 1000}k"
            match = re.findall(
                r"^\|\s*" + re.escape(label) + r"\s*\|\s*`([a-f0-9]{64})`\s*\|",
                doc,
                re.MULTILINE,
            )
            if match != [spec_digest(cfg, kind, capital)]:
                raise ValueError(f"前向候选配置哈希不符 {label}")
    if included and models.sha256_file(models.MODEL_DIR / "model.txt") != field(
        doc, "C3 模型 SHA-256"
    ):
        raise ValueError("前向模型哈希不符")
    if field(doc, "完整数据快照") != feed.FULL_HASH:
        raise ValueError("预注册数据快照不符")
    # The verified distributed frozen copy has a known byte fingerprint; for an
    # equivalent re-packed DuckDB file compare its canonical snapshot instead.
    if (
        feed.file_hash(feed.BASE / "quant_cb.duckdb")
        != "7ed12592d28a3185950100e48c3b6fb8b9f76ee9c870d1718e95c0ba9ea24aeb"
    ):
        stored = Store(feed.BASE, read_only=True)
        try:
            if (
                stored.snapshot(cfg.backtest.holdout_end.strftime("%Y%m%d"))
                != feed.FULL_HASH
            ):
                raise ValueError("服务器完整数据快照哈希不符")
        finally:
            stored.db.close()


def registration(state, seen, *, repair=None):
    repo = refresh_repo(state)
    doc = git(repo, "show", f"{TIP}:{DOCUMENT}").decode().replace("\r\n", "\n")
    receipt = state / "forward-v1" / "registration.json"
    if not field(doc, "签字", required=False):
        if receipt.exists():
            raise ValueError("已签署的预注册被移除签字")
        return None
    if field(doc, "签字") != "Ian":
        raise ValueError("前向签字人必须为 Ian")
    signed = datetime.fromisoformat(field(doc, "签署时间"))
    if signed.tzinfo is None or signed > seen:
        raise ValueError("签署时间须含时区且不晚于当前时间")
    base = field(doc, "代码提交号")
    if not re.fullmatch(r"[a-f0-9]{40}", base):
        raise ValueError("预注册代码提交号无效")
    revision = (
        git(repo, "log", "-1", "--format=%H", TIP, "--", DOCUMENT).decode().strip()
    )
    draft = git(repo, "show", f"{revision}^:{DOCUMENT}").decode().replace("\r\n", "\n")
    blank = re.sub(r"^(签字|签署时间)[：:].*$", r"\1：", doc, flags=re.MULTILINE)
    if blank != re.sub(r"^(签字|签署时间)[：:].*$", r"\1：", draft, flags=re.MULTILINE):
        raise ValueError("签署提交还修改了预登记内容")
    git(repo, "merge-base", "--is-ancestor", base, revision)
    pointer = state / "forward-v1/active.json"
    active_code = (
        json.loads(pointer.read_text(encoding="utf8"))["code"]
        if pointer.exists()
        else base
    )
    runtime = repair or active_code
    if runtime != base:
        if not re.fullmatch(r"[0-9a-f]{40}", runtime):
            raise ValueError("更正未指定有效代码提交")
        git(repo, "merge-base", "--is-ancestor", base, runtime)
        git(repo, "merge-base", "--is-ancestor", runtime, TIP)
        # An approved processing/implementation correction cannot change the
        # strategy definitions, parameters, model, historical evidence or design.
        git(
            repo,
            "diff",
            "--exit-code",
            "--quiet",
            base,
            runtime,
            "--",
            "config",
            "src",
            "scripts/forward_rules.py",
            "forward_cb/models.py",
            "artifacts/forward/c3",
            "runs/v2-ic",
            "docs/forward/design.md",
        )
    git(ROOT, "diff", "--exit-code", "--quiet", runtime, "--", *FREEZE)
    git(repo, "diff", "--exit-code", "--quiet", base, revision, "--", *FREEZE)
    checksum = hashlib.sha256(doc.encode()).hexdigest()
    if receipt.is_file():
        item = json.loads(receipt.read_text(encoding="utf8"))
        if (item["revision"], item["sha256"]) != (revision, checksum):
            raise ValueError("运行中的预注册内容发生变化")
        return item
    verify_parameters(doc)
    pushed = verified_push(repo, revision)
    effective = max(signed, pushed or seen)
    if effective > seen:
        raise ValueError("远端推送时间晚于本机时钟")
    value = {
        "revision": revision,
        "base": base,
        "sha256": checksum,
        "effective": effective.isoformat(),
        "observed_at": seen.isoformat(),
        "push_time_source": "GitHub repository activity"
        if pushed
        else "first remote observation",
    }
    tmp = receipt.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, indent=2) + "\n", encoding="utf8")
    tmp.replace(receipt)
    return value


def publish(state, folder, relative):
    """Build a new commit on the remote tip without checking out code or using force."""
    if os.environ.get("QUANT_CB_PUBLISH_SOCKET"):
        commit = subprocess.check_output(
            [
                sys.executable,
                str(ROOT / "ops/publish_client.py"),
                str(folder),
                str(relative),
            ],
            text=True,
            timeout=200,
        ).strip()
        if not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise ValueError("月报发布服务返回了无效的确认号")
        return commit
    repo = refresh_repo(state)
    tip = git(repo, "rev-parse", TIP).decode().strip()
    prefix = Path("runs/forward-v1") / relative
    git(repo, "read-tree", tip)
    files = sorted(folder.rglob("*"))
    if not files or not any(f.suffix == ".md" for f in files):
        raise ValueError("无法发布没有报告的目录")
    for f in files:
        if f.is_symlink() or not f.resolve().is_relative_to(folder.resolve()):
            raise ValueError("月报包含非本目录文件")
        if f.is_dir():
            continue
        if f.suffix not in (".md", ".csv", ".json", ".png"):
            raise ValueError("月报包含未识别类型")
        name = (prefix / f.relative_to(folder)).as_posix()
        blob = (
            git(repo, "hash-object", "-w", "--stdin", payload=f.read_bytes())
            .decode()
            .strip()
        )
        existing = git(repo, "ls-tree", tip, "--", name).decode()
        if existing and existing.split()[2] != blob:
            raise ValueError(f"已发布的原始月报不可覆盖 {name}")
        git(repo, "update-index", "--add", "--cacheinfo", "100644", blob, name)
    tree = git(repo, "write-tree").decode().strip()
    if tree == git(repo, "rev-parse", f"{tip}^{{tree}}").decode().strip():
        return tip
    ident = {
        f"GIT_{who}_{k}": v
        for who in ("AUTHOR", "COMMITTER")
        for k, v in (
            ("NAME", "quant-cb forward"),
            ("EMAIL", "forward@quant-cb.invalid"),
        )
    }
    commit = (
        git(
            repo,
            "commit-tree",
            tree,
            "-p",
            tip,
            "-m",
            f"Archive forward simulation {relative}",
            env=ident,
        )
        .decode()
        .strip()
    )
    git(repo, "push", "origin", f"{commit}:refs/heads/main")
    return commit
