"""Pre-registered, single-publication holdout run and read-only report export."""

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import traceback
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .config import load
from .store import Store


class Refused(ValueError):
    """Safe to disclose without revealing a partial performance result."""


def git(*args):
    result = subprocess.run(["git", *args], capture_output=True, check=False)
    if result.returncode:
        raise Refused("无法核验 Git 仓库或预注册的提交号")
    return result.stdout.decode("utf8").strip()


def paths():
    root = Path(git("rev-parse", "--show-toplevel")).resolve()
    if root != Path.cwd().resolve():
        raise Refused("请从仓库根目录运行")
    common = Path(git("rev-parse", "--git-common-dir")).resolve()
    return root, common / "quant-cb" / "holdout-v1.sqlite"


def read_registration(path):
    raw = path.read_bytes()
    document = raw.decode("utf-8-sig")
    signatures = re.findall(
        r"^签字[：:][ \t]*([^\r\n]*)$", document.replace("\r\n", "\n"), re.MULTILINE
    )
    signature = signatures[0].strip() if len(signatures) == 1 else ""
    if not re.search(r"[^\W_]", signature, re.UNICODE) or re.fullmatch(
        r"[\[【<（(]?(?:未签[字署名]?|待签[字署名]?|姓名|签名|签字人|待填写|未填写|请签字|TODO|TBD|N/?A|null)[\]】>）)]?",
        signature,
        re.IGNORECASE,
    ):
        raise Refused("预注册尚未签字或签字栏不唯一")
    fields = {
        "code_commit": ("签字前最终代码提交号", 40),
        "config_hash": ("策略配置 SHA-256", 64),
        "data_hash": ("完整规范化数据快照 SHA-256", 64),
    }
    result = {"signature": signature, "prereg_sha256": hashlib.sha256(raw).hexdigest()}
    for name, (label, length) in fields.items():
        matches = re.findall(
            rf"^\|[ \t]*{re.escape(label)}[^|\r\n]*\|[ \t]*`([a-f0-9]{{{length}}})`[ \t]*\|[ \t]*$",
            document.replace("\r\n", "\n"),
            re.MULTILINE,
        )
        if len(matches) != 1:
            raise Refused(f"预注册登记值缺失或不唯一：{label}")
        result[name] = matches[0]
    return result


def verify_repository(root, prereg, registration):
    if prereg.resolve() != (root / "docs/preregistration.md").resolve():
        raise Refused("须使用仓库中已提交的 docs/preregistration.md")
    git("ls-files", "--error-unmatch", "--", "docs/preregistration.md")
    if Path(__file__).resolve().parent != (root / "src/quant_cb").resolve():
        raise Refused("当前解释器加载的程序与本仓库不同")
    if git(
        "status", "--porcelain=v1", "--untracked-files=all", "--ignore-submodules=none"
    ):
        raise Refused("Git 工作区不干净，请先提交签字及必要改动")
    code = registration["code_commit"]
    if git("cat-file", "-t", code) != "commit":
        raise Refused("预注册代码提交号无效")
    if git("diff", "--name-only", "--no-ext-diff", code, "HEAD", "--", "src", "config"):
        raise Refused("src 或 config 与预注册代码提交不符")
    if any(
        row[:1] != "H"
        for row in git(
            "ls-files", "-v", "--", "src", "config", "docs/preregistration.md"
        ).splitlines()
    ):
        raise Refused("源码、配置或预注册文件启用了跳过工作区检查的 Git 标记")
    return git("rev-parse", "HEAD")


def record_error(ledger, stage, exc):
    from .engine import SettlementDataError

    frames = traceback.extract_tb(exc.__traceback__)
    entry = {
        "time_utc": datetime.now(UTC).isoformat(),
        "stage": stage,
        "exception": type(exc).__name__,
        "location": [f"{Path(f.filename).name}:{f.lineno}:{f.name}" for f in frames],
    }
    if isinstance(exc, Refused):
        entry["reason"] = str(exc)
    elif isinstance(exc, SettlementDataError):
        entry.update(code=exc.code, reason=exc.reason)
    with (ledger.parent / "errors.jsonl").open("a", encoding="utf8") as log:
        log.write(json.dumps(entry, ensure_ascii=False) + "\n")


def prepare_ledger(conn):
    conn.execute(
        "create table if not exists artifacts (name text primary key, body blob not null)"
    )
    conn.execute(
        "create table if not exists completion (id integer primary key check (id=1), receipt text not null)"
    )
    # An OS-backed SQLite transaction serializes worktrees and releases its
    # reservation on process death. The successful receipt is a permanent row.
    conn.execute("begin immediate")


def compute(store, cfg, registration):
    from .engine import simulate
    from .holdout_report import render_holdout_report
    from .pit import build

    window = cfg.backtest
    market = build(store, cfg, window.holdout_end, holdout=True)
    if market.snapshot != registration["data_hash"]:
        raise Refused("市场输入与已验证的数据快照不一致")
    cache = {}
    results = {
        label: simulate(market, cfg, "A", "real", style, cache, holdout=True)
        for label, style in (("A", "v1"), ("B2", "B2"), ("V-nocredit", "nocredit"))
    }
    return render_holdout_report(market, cfg, results, registration=registration)


def run_holdout(confirmed, prereg):
    if not confirmed:
        raise Refused("需要显式传入 --confirm-holdout")
    root, ledger = paths()
    ledger.parent.mkdir(parents=True, exist_ok=True)
    attempt = uuid4().hex
    stage = "运行锁"
    try:
        with closing(sqlite3.connect(ledger, timeout=0)) as conn:
            try:
                prepare_ledger(conn)
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise Refused("另一个留出期验证正在运行") from None
                raise
            if (
                conn.execute("select 1 from completion").fetchone()
                or (root / "runs/holdout-v1").exists()
            ):
                raise Refused("已有正式留出期结果，禁止第二次运行")

            stage = "预注册与版本核验"
            prereg = Path(prereg)
            if not prereg.is_file():
                raise Refused("找不到预注册文件")
            registration = read_registration(prereg)
            registration["record_commit"] = verify_repository(
                root, prereg, registration
            )
            cfg = load()
            if cfg.digest() != registration["config_hash"]:
                raise Refused("规范化配置哈希与预注册不一致")
            if cfg.execution.capital_yuan != 20000:
                raise Refused("留出期初始现金必须为 20000 元")
            registration.update(
                period_start=str(cfg.backtest.holdout_start),
                period_end=str(cfg.backtest.holdout_end),
            )
            stage = "完整快照核验"
            with (
                open(os.devnull, "w", encoding="utf8") as sink,
                redirect_stdout(sink),
                redirect_stderr(sink),
            ):
                store = Store(root / "data/window_audit", read_only=True)
                try:
                    store.db.begin()
                    digest = store.snapshot(cfg.backtest.holdout_end.strftime("%Y%m%d"))
                    if digest != registration["data_hash"]:
                        raise Refused("完整数据快照哈希与预注册不一致")
                    stage = "组合计算与报告生成"
                    files = compute(store, cfg, registration)
                finally:
                    store.db.close()
            stage = "结果封存"
            if "report.md" not in files or not files["report.md"]:
                raise ValueError("缺少主报告")
            if (
                verify_repository(root, prereg, registration)
                != registration["record_commit"]
                or read_registration(prereg)["prereg_sha256"]
                != registration["prereg_sha256"]
            ):
                raise Refused("运行期间预注册或代码版本发生变化")
            for name, body in files.items():
                if (
                    Path(name).is_absolute()
                    or ".." in Path(name).parts
                    or not isinstance(body, bytes)
                ):
                    raise ValueError("报告文件无效")
                conn.execute("insert into artifacts values (?, ?)", (name, body))
            receipt = {
                **registration,
                "attempt": attempt,
                "completed_utc": datetime.now(UTC).isoformat(),
            }
            conn.execute(
                "insert into completion values (1, ?)",
                (json.dumps(receipt, ensure_ascii=False),),
            )
            # Report bytes and one-time lock become visible in the same commit.
            conn.commit()
    except (Exception, KeyboardInterrupt) as exc:
        # An interrupt after SQLite committed cannot turn a publication into a retry.
        if stage == "结果封存" and ledger.is_file():
            with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as db:
                row = db.execute("select receipt from completion").fetchone()
                if row and json.loads(row[0]).get("attempt") == attempt:
                    return "正式结果已封存，可用 quant-cb holdout-report 导出。"
        record_error(ledger, stage, exc)
        if isinstance(exc, Refused):
            raise
        raise Refused(
            f"留出期在“{stage}”阶段中止。错误位置已登记，未发布结果。"
        ) from None
    try:
        return f"正式结果已封存。报告 {export_completed()}"
    except (ValueError, OSError, sqlite3.Error):
        return (
            "正式结果已封存。报告副本导出失败，可用 quant-cb holdout-report 重新导出。"
        )


def export_completed():
    root, ledger = paths()
    if not ledger.is_file():
        raise Refused("没有已完成的留出期结果")
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True)) as conn:
        if not conn.execute("select 1 from completion").fetchone():
            raise Refused("没有已完成的留出期结果")
        target = root / "runs/holdout-v1"
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as work:
            staging = Path(work) / "result"
            for name, body in conn.execute(
                "select name,body from artifacts order by name"
            ):
                if target.exists():
                    path = target / name
                    if not path.is_file() or path.read_bytes() != body:
                        raise Refused(
                            "报告副本与封存原件不同，请先将该副本移至其他目录保存"
                        )
                else:
                    path = staging / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(body)
            if staging.exists():
                staging.rename(target)
    return target / "report.md"
