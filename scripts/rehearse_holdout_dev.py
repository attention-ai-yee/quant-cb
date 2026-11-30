"""Rehearse the CLI in a temporary repo using only the registered 2019–2023 DB."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
import pandas as pd
import yaml

from quant_cb.config import load


def main():
    root = Path.cwd()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reference", type=Path, default=Path("runs/development-bb9d5eae4f5a.json")
    )
    parser.add_argument("--db-dir", type=Path, default=Path("data"))
    args = parser.parse_args()
    manifest = json.loads(args.reference.read_text(encoding="utf8"))
    source = args.db_dir / "quant_cb.duckdb"
    with duckdb.connect(str(source), read_only=True) as db:
        last = db.execute("select max(trade_date) from cb_daily").fetchone()[0]
    if last != "20231229":
        raise ValueError("演练只接受截至 2023-12-29 的开发期原库")
    with TemporaryDirectory(prefix="quant-cb-dev-rehearsal-") as temp:
        repo = Path(temp)
        shutil.copytree(
            root / "src/quant_cb",
            repo / "src/quant_cb",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        shutil.copytree(root / "config", repo / "config")
        shutil.copyfile(root / ".gitignore", repo / ".gitignore")
        data = repo / "data/window_audit"
        data.mkdir(parents=True)
        shutil.copyfile(source, data / "quant_cb.duckdb")
        path = repo / "config/strategy_v1.yaml"
        raw = yaml.safe_load(path.read_text(encoding="utf8"))
        raw["backtest"].update(
            dev_start="2018-10-08",
            dev_end="2018-12-28",
            holdout_start="2019-01-02",
            holdout_end="2023-12-29",
        )
        path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf8")
        env = {
            **os.environ,
            "PYTHONPATH": str(repo / "src"),
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
        }

        def git(*args):
            return (
                subprocess.check_output(
                    [
                        "git",
                        "-c",
                        "user.name=Development Fixture",
                        "-c",
                        "user.email=rehearsal@example.invalid",
                        *args,
                    ],
                    cwd=repo,
                    env=env,
                )
                .decode()
                .strip()
            )

        git("init", "-q")
        git("add", ".")
        git("commit", "-qm", "Development rehearsal code")
        code = git("rev-parse", "HEAD")
        (repo / "docs").mkdir()
        (repo / "docs/preregistration.md").write_text(
            f"# 开发期演练夹具\n\n| 签字前最终代码提交号 | `{code}` |\n"
            f"| 策略配置 SHA-256 | `{load(path).digest()}` |\n"
            f"| 完整规范化数据快照 SHA-256 | `{manifest['data_hash']}` |\n"
            "签字：Development fixture only\n",
            encoding="utf8",
        )
        git("add", "docs")
        git("commit", "-qm", "Development rehearsal fixture")
        command = [
            sys.executable,
            "-m",
            "quant_cb.cli",
            "holdout",
            "--confirm-holdout",
            "--prereg",
            "docs/preregistration.md",
        ]
        run = subprocess.run(
            command, cwd=repo, env=env, capture_output=True, check=False
        )
        if run.returncode:
            error_log = repo / ".git/quant-cb/errors.jsonl"
            if error_log.is_file():
                print(error_log.read_text(encoding="utf8"))
            raise RuntimeError(run.stderr.decode("utf8"))
        results = repo / "runs/holdout-v1"
        summary = json.loads((results / "summary.json").read_text(encoding="utf8"))
        for label, archived in (("A", "A"), ("B2", "B2"), ("V-nocredit", "nocredit")):
            record = manifest["runs"][archived]
            nav = pd.read_csv(results / label / "nav.csv")
            expected = pd.read_csv(args.reference.parent / record["run"] / "nav.csv")
            pd.testing.assert_frame_equal(nav, expected, atol=1e-7, rtol=1e-12)
            print(f"{label}：逐日净值与开发期归档一致，{len(nav)} 个交易日")
        if abs(summary["metrics"]["B1"]["cagr"] - manifest["b1_cagr"]) > 1e-12:
            raise ValueError("开发期 B1 与原归档有差异")
        second = subprocess.run(
            command, cwd=repo, env=env, capture_output=True, check=False
        )
        if second.returncode == 0 or "禁止第二次运行" not in second.stderr.decode(
            "utf8"
        ):
            raise ValueError("第二次运行未被封存锁拒绝")
        print("B1 年化与归档一致；重复运行被拒绝。")


if __name__ == "__main__":
    main()
