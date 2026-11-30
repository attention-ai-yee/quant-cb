"""Exercise the installed CLI in disposable Git repositories with fictional data."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

import pytest
import yaml

from quant_cb import demo
from quant_cb.config import load
from quant_cb.store import Store


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def commit(repo):
    git(repo, "add", "-A")
    git(
        repo,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-qm",
        "test fixture",
    )
    return git(repo, "rev-parse", "HEAD")


def cli(repo, *options):
    return subprocess.run(
        [sys.executable, "-m", "quant_cb.cli", *options],
        cwd=repo,
        env={
            **os.environ,
            "PYTHONPATH": str(repo / "src"),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf8",
        timeout=90,
        check=False,
    )


def run(repo):
    return cli(
        repo, "holdout", "--confirm-holdout", "--prereg", "docs/preregistration.md"
    )


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    repo = tmp_path_factory.mktemp("fictional-signed")
    shutil.copytree(
        "src/quant_cb",
        repo / "src/quant_cb",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    shutil.copytree("config", repo / "config")
    shutil.copyfile(".gitignore", repo / ".gitignore")
    db = repo / "data/window_audit"
    with pytest.MonkeyPatch.context() as m:
        m.setattr(demo, "TemporaryDirectory", lambda: nullcontext(db))
        demo.demo_market(load())
    cfg_path = repo / "config/strategy_v1.yaml"
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf8"))
    raw["backtest"].update(
        dev_start="2018-10-08",
        dev_end="2018-12-28",
        holdout_start="2019-01-02",
        holdout_end="2019-02-15",
    )
    cfg_path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf8")
    c = load(cfg_path)
    store = Store(db, read_only=True)
    try:
        digest = store.snapshot("20190215")
    finally:
        store.db.close()
    git(repo, "init", "-q")
    code = commit(repo)
    (repo / "docs").mkdir()
    (repo / "docs/preregistration.md").write_text(
        f"| 策略配置 SHA-256 | `{c.digest()}` |\n"
        f"| 签字前最终代码提交号 | `{code}` |\n"
        f"| 完整规范化数据快照 SHA-256 | `{digest}` |\n签字：Fixture\n",
        encoding="utf8",
    )
    commit(repo)
    return repo


@pytest.fixture
def repo(template, tmp_path):
    return Path(shutil.copytree(template, tmp_path / "copy"))


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ("unsigned", "未签字"),
        ("config", "规范化配置哈希"),
        ("snapshot", "完整数据快照哈希"),
        ("changed_data", "完整数据快照哈希"),
        ("source", "预注册代码提交不符"),
        ("config_bytes", "预注册代码提交不符"),
        ("dirty", "工作区不干净"),
    ],
)
def test_preconditions(repo, change, error):
    path = repo / "docs/preregistration.md"
    text = path.read_text(encoding="utf8")
    if change == "unsigned":
        path.write_text(text.replace("签字：Fixture", "签字："), encoding="utf8")
    elif change in ("config", "snapshot"):
        line = next(
            line
            for line in text.splitlines()
            if ("策略配置" if change == "config" else "数据快照") in line
        )
        path.write_text(text.replace(line.split("`")[1], "f" * 64), encoding="utf8")
    elif change == "source":
        (repo / "src/quant_cb/__init__.py").write_text("# changed\n", encoding="utf8")
    elif change == "config_bytes":
        with (repo / "config/strategy_v1.yaml").open("a", encoding="utf8") as f:
            f.write("\n# Identical normalized strategy, different registered file.\n")
    elif change == "changed_data":
        store = Store(repo / "data/window_audit")
        try:
            store.db.execute("update cb_daily set open = open + 0.01 where vol > 0")
        finally:
            store.db.close()
    else:
        (repo / "untracked.txt").write_text("dirty")
    if change not in {"dirty", "changed_data"}:
        commit(repo)
    result = run(repo)
    assert result.returncode and error in result.stdout
    assert not (repo / "runs/holdout-v1").exists()


def test_failed_run_is_sealed_only_after_success(repo):
    path = repo / "src/quant_cb/holdout_report.py"
    with path.open("a", encoding="utf8") as f:
        f.write("""
_real_render = render_holdout_report
def render_holdout_report(*args, **kwargs):
    result = _real_render(*args, **kwargs)
    from pathlib import Path
    if Path('runs/inject-failure').exists():
        print('FAKE_PNL_1234567')
        raise ValueError('FAKE_PNL_1234567')
    return result
""")
    code = commit(repo)
    registration = repo / "docs/preregistration.md"
    text = registration.read_text(encoding="utf8")
    line = next(r for r in text.splitlines() if "代码提交" in r)
    registration.write_text(text.replace(line.split("`")[1], code), encoding="utf8")
    commit(repo)
    (repo / "runs").mkdir()
    flag = repo / "runs/inject-failure"
    flag.touch()
    failed = run(repo)
    assert failed.returncode and "组合计算与报告生成" in failed.stdout
    assert "FAKE_PNL_1234567" not in failed.stdout
    log = (repo / ".git/quant-cb/errors.jsonl").read_text(encoding="utf8")
    assert "FAKE_PNL_1234567" not in log
    assert json.loads(log)["location"][-1].endswith(":render_holdout_report")
    assert list((repo / "runs").iterdir()) == [flag]
    ledger = repo / ".git/quant-cb/holdout-v1.sqlite"
    with sqlite3.connect(ledger) as db:
        for table in ("completion", "artifacts"):
            assert db.execute(f"select count(*) from {table}").fetchone() == (0,)
    flag.unlink()
    success = run(repo)
    assert success.returncode == 0, success.stdout
    report = repo / "runs/holdout-v1/report.md"
    first = report.read_bytes()
    second = run(repo)
    assert second.returncode and "禁止第二次运行" in second.stdout
    assert report.read_bytes() == first
    linked = repo.parent / "linked-worktree"
    git(repo, "worktree", "add", "--detach", str(linked), "HEAD")
    from_linked = run(linked)
    assert from_linked.returncode and "禁止第二次运行" in from_linked.stdout
    report.parent.rename(repo / "runs/preserved-copy")
    assert run(repo).returncode != 0
    assert cli(repo, "holdout-report").returncode == 0
    assert report.read_bytes() == first


def test_concurrent_writer_and_missing_confirmation(repo):
    no_flag = cli(repo, "holdout", "--prereg", "docs/preregistration.md")
    assert no_flag.returncode and "--confirm-holdout" in no_flag.stdout
    assert not (repo / ".git/quant-cb").exists()
    folder = repo / ".git/quant-cb"
    folder.mkdir()
    with sqlite3.connect(folder / "holdout-v1.sqlite") as db:
        db.execute("begin immediate")
        result = run(repo)
        assert result.returncode and "正在运行" in result.stdout
