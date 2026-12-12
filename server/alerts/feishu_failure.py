"""Ordered failure and recovery deliveries, with durable retry and incident deduplication."""

import hashlib
import json
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

JOBS = {
    "registration": "签署检查",
    "daily": "每日收盘",
    "weekly": "周检查",
    "monthly": "月报",
    "notice-backup": "备用公告",
    "public-quotes": "备用行情",
    "public-compare": "双源对账",
    "valuation-ready": "估值查询",
    "result-notify": "报告推送",
    "observations": "运行核验",
    "board": "模拟看板",
    "reserve": "备用正股及指数",
    "board-health": "看板运行状态",
    "provider-health": "权限检查",
    "test": "告警联调",
}
DB = Path("/var/lib/quant-cb-incidents/queue.sqlite")


def detail_status(job, result, status, base=Path("/var/lib")):
    if result == "success":
        return status
    if job == "public-compare":
        path = base / "quant-cb-public-quotes/latest-faults.json"
        if path.exists():
            try:
                keys = json.loads(path.read_text(encoding="utf8"))
                if (
                    keys
                    and isinstance(keys, list)
                    and all(
                        re.fullmatch(r"\d{4}-\d{2}-\d{2}/[A-Za-z_]+/[0-9a-f]{10}", k)
                        for k in keys
                    )
                ):
                    return status + "/" + ",".join(sorted(keys))[:700]
            except (ValueError, TypeError, OSError):
                pass
    if job in {"daily", "weekly", "monthly", "registration"}:
        path = base / "quant-cb/forward-v1/operations.sqlite"
        try:
            with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as conn:
                row = conn.execute(
                    "SELECT requested_at,status,detail FROM attempts WHERE kind=? ORDER BY rowid DESC LIMIT 1",
                    (job,),
                ).fetchone()
                if row and row[1] == "failed":
                    detail = row[2] or ""
                    dates = re.findall(r"\d{4}-\d{2}-\d{2}", detail)
                    day = dates[0] if dates else row[0][:10]
                    return f"{status}/{day}/{hashlib.sha256(detail.encode()).hexdigest()[:10]}"
        except (sqlite3.Error, OSError, ValueError):
            pass
    return status


def enqueue(db, job, result, status, at):
    if job not in JOBS:
        raise ValueError("unknown systemd job")
    db.execute("BEGIN IMMEDIATE")
    with db:
        if result == "success" and not any(
            db.execute(
                "SELECT 1 FROM " + table + " WHERE job=? LIMIT 1", (job,)
            ).fetchone()
            for table in ("incident", "queue")
        ):
            return False
        db.execute(
            "INSERT INTO queue(job,result,status,at) VALUES(?,?,?,?)",
            (job, result, status, at),
        )
        return True


def drain(db, push):
    # A failed job cannot block deliveries about another job. Preserve per-job ordering.
    failed = set()
    for seq, job, result, status, at in db.execute(
        "SELECT * FROM queue ORDER BY seq"
    ).fetchall():
        if job in failed:
            continue
        old = db.execute(
            "SELECT reason,opened,reminded FROM incident WHERE job=?", (job,)
        ).fetchone()
        reason = result + "/" + status
        opened = at
        reminded = 0
        title = None
        if result == "success":
            if old:
                title = "已恢复"
        elif not old or old[0] != reason:
            title = "失败"
        else:
            _, opened, reminded = old
            if not reminded and at - opened >= 3600:
                title, reminded = "持续失败", 1
        if title:
            stamp = datetime.fromtimestamp(at, ZoneInfo("Asia/Shanghai")).isoformat(
                timespec="seconds"
            )
            try:
                push(
                    f"【可转债前向模拟】{JOBS[job]}{title}\n北京时间 {stamp}\n任务 {job}，退出状态 {reason}"
                )
            except Exception as exc:
                print(f"{job} delivery failed: {type(exc).__name__}", file=sys.stderr)
                failed.add(job)
                continue
        with db:
            if result == "success":
                db.execute("DELETE FROM incident WHERE job=?", (job,))
            else:
                db.execute(
                    "INSERT OR REPLACE INTO incident VALUES(?,?,?,?)",
                    (job, reason, opened, reminded),
                )
            db.execute("DELETE FROM queue WHERE seq=?", (seq,))
    return int(bool(failed))


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS queue(seq INTEGER PRIMARY KEY,job TEXT,result TEXT,status TEXT,at REAL);
        CREATE TABLE IF NOT EXISTS incident(job TEXT PRIMARY KEY,reason TEXT,opened REAL,reminded INTEGER);
    """)


if __name__ == "__main__":
    with sqlite3.connect(DB, timeout=30) as db:
        initialize(db)
        if sys.argv[1] == "enqueue":
            job, result, status = sys.argv[2:]
            sys.exit(
                0
                if enqueue(
                    db, job, result, detail_status(job, result, status), time.time()
                )
                else 3
            )
        if sys.argv[1] != "dispatch":
            raise SystemExit("unknown operation")
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from notify_results import send

        sys.exit(drain(db, send))
