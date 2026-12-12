"""Audit the active forward state without fetching data, generating signals or publishing."""

import argparse
import json
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from forward_cb.feed import check_batch, file_hash
from forward_cb.monthly import inspect_day
from forward_cb.state import active_state
from forward_cb.terminal import unresolved
from quant_cb.config import load
from quant_cb.strategy import universe

TZ = ZoneInfo("Asia/Shanghai")
CHECKS = ("ledger", "fills", "risk", "timely")


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def write(path, body):
    path.parent.mkdir(exist_ok=True, parents=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(body, encoding="utf8")
    tmp.replace(path)


def query(db, sql):
    if not db.is_file():
        return []
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute(sql).fetchall()


def audit_history(state):
    days = sorted((state / "forward-v1/days").glob("????-??-??"))
    if not days:
        raise ValueError("没有可核验的前向日账")
    cfg = load()
    expected = {
        f"{k}-{n}k" for k in ("C1", "C1-W", "C2", "C3", "B1", "B2") for n in (20, 40)
    }
    rng = {
        (n, f, i)
        for n in (20000, 40000)
        for f in ("weekly", "monthly")
        for i in range(1, 1001)
    }
    previous = orders = holdings = None
    audits = []
    errors = []
    totals = Counter()
    for day in days:
        meta = read(day / "meta.json")
        if meta["first"] != days[0].name or meta["day"] != day.name:
            raise ValueError(f"{day.name} 账本日期或基期错误")
        previous, orders, holdings, records = inspect_day(
            day, previous, orders, holdings, state
        )
        if set(previous.index) != expected:
            raise ValueError(f"{day.name} 账户不完整")
        controls = pd.read_csv(day / "random.csv")
        if (
            len(controls) != len(rng)
            or set(zip(controls.capital, controls.frequency, controls.seed)) != rng
            or not np.isfinite(controls[["nav", "max_drawdown", "cagr"]]).all().all()
        ):
            raise ValueError(f"{day.name} R 对照组缺失、重复或数值异常")
        for record in records:
            failed = [k for k in CHECKS if not record[k]]
            if failed:
                errors.append(
                    f"{day.name} {record['account']} {'/'.join(failed)} {record.get('order_errors', '')}"
                )
            if record["account"].startswith("C"):
                totals.update(json.loads(record.get("order_outcomes", "{}")).values())
        trades = pd.read_csv(day / "trades.csv")
        panel = pd.read_parquet(state / "forward-pit" / (day.name + ".parquet")).xs(
            pd.Timestamp(day.name), level="day"
        )
        pool = universe(panel, cfg)
        blocked = pool.loc[pool.reasons.eq("F4")]
        unknown = blocked.loc[blocked.remain_yi.isna()].index
        contract = state / "forward-inputs" / day.name / "cb_contract.parquet"
        starts = (
            pd.read_parquet(contract, columns=["ts_code", "conv_start_date"])
            .set_index("ts_code", verify_integrity=True)
            .conv_start_date.reindex(unknown)
        )
        before = starts.notna() & starts.gt(day.name.replace("-", ""))
        gap = [r.Index for r in panel.itertuples() if unresolved(r, cfg)]
        quality = day / "feature-quality.json"
        fields = read(quality) if quality.exists() else []
        batches = read(state / "forward-inputs" / day.name / "manifest.json")
        audits.append(
            dict(
                day=day.name,
                ledger_sha256=file_hash(day / "meta.json"),
                pit_sha256=file_hash(state / "forward-pit" / (day.name + ".parquet")),
                outcomes={
                    r["account"]: json.loads(r["order_outcomes"])
                    for r in records if r["account"].startswith("C")
                },
                checks=sum(all(r[k] for k in CHECKS) for r in records),
                accounts=len(records),
                b1=sum(r["ledger"] for r in records if r["account"].startswith("B1-")),
                pre_close_gap=next(
                    r["index_pre_close_gap"]
                    for r in records
                    if "index_pre_close_gap" in r
                ),
                fills=len(trades),
                candidate_fills=int(trades.account.str.startswith("C").sum()),
                pending=int(orders.account.str.startswith("C").sum()),
                random=len(controls),
                eligible=int(pool.eligible.sum()),
                f4_unknown=unknown.tolist(),
                f4_pre_conversion=starts.index[before].tolist(),
                f4_review=starts.index[~before].tolist(),
                f4_below=blocked.loc[blocked.remain_yi.notna()].index.tolist(),
                unresolved_delist=gap,
                feature_quality=fields,
                fallback=batches.get("provider_fallbacks", []),
                notices_to_review=batches.get("notice_review", []),
                balance_audit=batches.get("balance_audit", {}),
                estimated=sum(r["estimated_settlements"] for r in records),
                stopped=previous.index[previous.stopped.eq(True)].tolist(),
            )
        )
    return audits, dict(totals), errors


def snapshot(base, now):
    canonical = base / "quant-cb"
    state = active_state(canonical)
    pointer = canonical / "forward-v1/active.json"
    revision = read(pointer) if pointer.is_file() else {"id": "original"}
    batches = sorted((state / "forward-inputs").glob("*/manifest.json"))
    for p in batches:
        check_batch(p.parent)
        m = read(p)
        for key, file in (
            ("quotes_sha256", "cb_daily.csv"),
            ("notices_sha256", "notices.json"),
            ("notice_observations_sha256", "notice-observations.json"),
        ):
            if (
                key in m
                and file_hash(state / "market" / p.parent.name / file) != m[key]
            ):
                raise ValueError(f"{p.parent.name} {file} 原始归档摘要不符")
    history, orders, errors = audit_history(state)
    warnings = []
    tip = history[-1]["day"]
    today = now.date().isoformat()
    cal = pd.read_parquet(batches[-1].parent / "announced_calendar.parquet")
    dates = cal.cal_date.astype(str)
    cutoff = now.date() if now.hour >= 23 else (now.date() - timedelta(days=1))
    if dates.max() < today.replace("-", ""):
        errors.append("已封存日历不足以覆盖今天")
    missing = dates[
        cal.is_open.astype(str).eq("1")
        & dates.gt(tip.replace("-", ""))
        & dates.le(cutoff.strftime("%Y%m%d"))
    ]
    if len(missing):
        errors.append("缺少交易日日账 " + ",".join(missing))
    checks = sorted((base / "quant-cb-provider-health/checks").glob("*.json"))
    provider = read(checks[-1]) if checks else {}
    if not provider or now - datetime.fromisoformat(provider["at"]) > timedelta(
        hours=30
    ):
        errors.append("权限探测记录缺失或超过 30 小时")
    unavailable = set(provider.get("uncovered", []))
    if "daily" in unavailable and any(
        item.get("source") == "equity-reserve" and item.get("day") == tip
        for item in history[-1]["fallback"]
    ):
        unavailable.remove("daily")
        warnings.append(tip + " 正股日线采用已核实的独立三源归档，主源仍不可用")
    if unavailable:
        errors.append("必要接口不可用 " + ",".join(sorted(unavailable)))
    if not provider.get("alternate"):
        warnings.append("没有已验证的备用 Tushare 凭据")
    for row in history:
        high = [r["feature"] for r in row["feature_quality"] if r["over_threshold"]]
        if high:
            warnings.append(row["day"] + " C3 缺失率超过 5% " + ",".join(high))
        if row["unresolved_delist"]:
            warnings.append(
                row["day"] + " 摘牌待核实 " + ",".join(row["unresolved_delist"])
            )
        if any(item.get("source") != "unavailable" for item in row["fallback"]):
            warnings.append(row["day"] + " 已使用备用数据")
        if row["balance_audit"].get("quarantined_revisions"):
            warnings.append(row["day"] + " 出现同一披露的余额修订，已隔离待审")
    outbox = base / "quant-cb-result-notifications/receipts.sqlite"
    public = base / "quant-cb-public-quotes"
    faults = public / "latest-faults.json"
    operations = query(
        canonical / "forward-v1/operations.sqlite",
        "SELECT kind,requested_at,status FROM attempts WHERE rowid IN "
        "(SELECT MAX(rowid) FROM attempts GROUP BY kind) ORDER BY kind",
    )
    pending = sorted(
        f.stem for f in (base / "quant-cb-valuation-wait").glob("*.pending")
    )
    failures = query(outbox, "SELECT key,category FROM failures")
    incidents = query(
        base / "quant-cb-incidents/queue.sqlite", "SELECT job,reason FROM incident"
    )
    latest = []
    for path in (public / "reconciled-v1" / tip).glob("*/*/result.json"):
        data = read(path)
        if (
            data["hashes"]["bars"]
            == read(state / "forward-inputs" / tip / "manifest.json")["files"][
                "cb_daily.parquet"
            ]
        ):
            latest.append(
                {
                    k: data[k]
                    for k in (
                        "capture",
                        "passed",
                        "scoped_traded",
                        "seven_price_vol_amount_all_agree",
                    )
                }
            )
    if not latest:
        warnings.append(tip + " 尚无双源核对凭证")
    return dict(
        at=now.isoformat(),
        revision=revision,
        path=str(state),
        inputs=len(batches),
        days=history,
        orders=orders,
        checks=sum(d["checks"] for d in history),
        accounts=sum(d["accounts"] for d in history),
        b1=sum(d["b1"] for d in history),
        fills=sum(d["fills"] for d in history),
        provider=provider,
        public=latest,
        public_faults=read(faults) if faults.exists() else None,
        jobs=operations,
        pending=pending,
        incidents=incidents,
        notification_failures=failures,
        errors=errors,
        warnings=warnings,
    )


def markdown(data):
    last = data["days"][-1]
    health = data["provider"]
    good = sum(v == "正常" for v in health.get("checks", {}).values())
    rows = [
        "# 前向模拟运行核验",
        "",
        f"核验时间 {data['at']}，活动版本 {data['revision']['id']}，最后交易日 {last['day']}。",
        f"输入 {data['inputs']} 批，账户日通过 {data['checks']}/{data['accounts']}，B1 通过 {data['b1']} 条，共 {data['fills']} 笔成交。",
        f"主源权限可读 {good}/11，预计到期日 {health.get('estimated_expiry', '待确认')}。等待估值 {len(data['pending'])} 天。",
        f"飞书待重试 {len(data['notification_failures'])} 条，未恢复事件 {len(data['incidents'])} 个。",
        f"最近收盘仅因 F4 排除且余额未知 {len(last['f4_unknown'])} 只，已知低于门槛 {len(last['f4_below'])} 只。",
        f"余额未知中尚未进入转股期 {len(last['f4_pre_conversion'])} 只，其余待核实 {', '.join(last['f4_review']) or '无'}。",
        "",
        "| 任务 | 最近开始 | 状态 |",
        "|---|---|---|",
        *[f"| {job} | {when} | {status} |" for job, when, status in data["jobs"]],
        "",
        "| 日期 | 通过 | 成交 | 候选挂单 | 合格券 | R | 估算结算 |",
        "|---|---:|---:|---:|---:|---:|---:|",
        *[
            f"| {d['day']} | {d['checks']}/{d['accounts']} | {d['fills']} | {d['pending']} | {d['eligible']} | {d['random']} | {d['estimated']} |"
            for d in data["days"]
        ],
        "",
        "## 双源对账与异常",
        "",
        *[
            f"- {p['capture']} 七项一致 {p['seven_price_vol_amount_all_agree']}/{p['scoped_traded']}。"
            for p in data["public"]
        ],
        *[f"- 对账异常 {issue}" for issue in data["public_faults"] or []],
        *[f"- 失败 {issue}" for issue in data["errors"]],
        *[f"- 提示 {issue}" for issue in data["warnings"]],
    ]
    return "\n".join(rows) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, default=Path("/var/lib"))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    data = snapshot(args.base, datetime.now(TZ))
    report = markdown(data)
    if args.output:
        write(
            args.output / "status.json",
            json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        )
        write(args.output / "status.md", report)
    print(report)
    return int(bool(data["errors"]))


if __name__ == "__main__":
    sys.exit(main())
