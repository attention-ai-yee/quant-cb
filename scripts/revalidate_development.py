"""Freeze the development slice of the full store and recheck the registered D verdicts."""

import argparse
import csv
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb
import pandas as pd

from quant_cb.announcements import coupon_inputs
from quant_cb.audit import audit
from quant_cb.config import load
from quant_cb.pit import build
from quant_cb.research import development
from quant_cb.store import TABLES, Store

FULL = Path("data/window_audit")
SLICE = Path("data/revalidated_dev")
OLD = Path("data")
OUT = Path("docs/presign")
RUNS = Path("runs/revalidated")
ORIGINAL = Path("runs/development-bb9d5eae4f5a.json")


def freeze(cutoff):
    SLICE.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=SLICE) as tmp:
        dest = Path(tmp) / "quant_cb.duckdb"
        source = (FULL / dest.name).resolve().as_posix().replace("'", "''")
        with duckdb.connect(str(dest)) as db:
            db.execute(f"attach '{source}' as original (read_only)")
            db.begin()
            tables = db.execute("show tables from original").fetchall()
            for (name,) in tables:
                if name == "requests":
                    # Request coverage is metadata. Store.snapshot clips its ranges at cutoff.
                    db.execute("create table requests as from original.requests")
                elif name in TABLES:
                    db.execute(
                        f'create table "{name}" as from original."{name}" where available_date <= ?',
                        [cutoff],
                    )
            db.commit()
        os.replace(dest, SLICE / dest.name)
    source, sliced = Store(FULL, read_only=True), Store(SLICE, read_only=True)
    try:
        if not source.db.execute(
            "select 1 from trade_cal where cal_date > ? limit 1", [cutoff]
        ).fetchone():
            raise ValueError("完整库缺少审计窗口日历")
        digest = sliced.snapshot(cutoff)
        if digest != source.snapshot(cutoff):
            raise ValueError("开发期切片与完整库的同截止日哈希不一致")
        print("开发期切片", cutoff, digest, flush=True)
    finally:
        source.db.close()
        sliced.db.close()


def scalar(value):
    if pd.isna(value):
        return None
    return value.item() if hasattr(value, "item") else value


def json_text(row):
    return json.dumps(row, ensure_ascii=False, sort_keys=True, allow_nan=False)


def row_values(frame, key, fields):
    return {k: scalar(frame.at[key, k]) if k in frame else None for k in fields}


def delta(name, keys, old, new, writer):
    """Compare the union of natural keys. Preserve every changed field, including nulls."""

    def keyed(frame):
        if frame.empty:
            frame = frame.reindex(columns=frame.columns.union(keys))
        if frame.duplicated(keys).any():
            raise ValueError(f"{name} 主键不唯一")
        return frame.set_index(keys)

    a, b = keyed(old), keyed(new)
    left, right = a.index.difference(b.index), b.index.difference(a.index)
    both = a.index.intersection(b.index)
    cols = a.columns.union(b.columns)
    one, two = a.reindex(index=both, columns=cols), b.reindex(index=both, columns=cols)
    changed = ~(one.eq(two).fillna(False) | (one.isna() & two.isna()))
    updates = changed.index[changed.any(axis=1)]
    for kind, index in (("删除", left), ("新增", right), ("修改", updates)):
        for key in index:
            use = (
                list(cols[changed.loc[key]])
                if kind == "修改"
                else list((a if kind == "删除" else b).columns)
            )

            values = key if isinstance(key, tuple) else (key,)
            obj = dict(zip(keys, map(scalar, values), strict=True))
            writer.writerow(
                [
                    name,
                    kind,
                    obj.get("ts_code", ""),
                    json_text(obj),
                    json_text(row_values(a, key, use)) if kind != "新增" else "",
                    json_text(row_values(b, key, use)) if kind != "删除" else "",
                ]
            )
    return [name, len(a), len(b), len(left), len(right), len(updates)]


def compare_inputs(old, new, cutoff):
    summary = []
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "development_input_changes.csv").open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        writer = csv.writer(f)
        writer.writerow(["table", "change", "code", "natural_key", "old", "new"])
        for name in sorted((old.tables() | new.tables()) & TABLES.keys()):
            a, b = [
                s.read(name, cutoff) if name in s.tables() else pd.DataFrame()
                for s in (old, new)
            ]
            summary.append(delta(name, TABLES[name][1], a, b, writer))
        schedules = []
        for s in (old, new):
            coupons, _ = coupon_inputs(
                s, s.read("cb_basic", cutoff), s.read("trade_cal", cutoff), cutoff
            )
            schedules.append(coupons.loc[coupons.pay_date.le(cutoff)])
        summary.append(
            delta("effective_coupon", TABLES["coupon"][1], *schedules, writer)
        )
        covered = []
        keys = ["api", "start", "end"]
        for s in (old, new):
            spans = set()
            for api, params in s.db.execute(
                "select api,params from requests where api in ('cb_call','terminal','coupon')"
            ).fetchall():
                p = json.loads(params)
                start, end = p.get("start_date"), p.get("end_date")
                if start and end and start <= cutoff:
                    spans.add((api, start, min(end, cutoff)))
            covered.append(pd.DataFrame(sorted(spans), columns=keys))
        summary.append(delta("snapshot_coverage", keys, *covered, writer))
    pd.DataFrame(
        summary,
        columns=["table", "old_rows", "new_rows", "removed", "added", "modified"],
    ).to_csv(OUT / "development_input_counts.csv", index=False, encoding="utf-8-sig")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "run"])
    action = parser.parse_args().action
    cfg = load()
    cutoff = cfg.guard(cfg.backtest.dev_end).strftime("%Y%m%d")
    archive = json.loads(ORIGINAL.read_text(encoding="utf8"))
    if cfg.digest() != archive["config_hash"]:
        raise ValueError("策略配置与开发期登记不一致")
    if action == "prepare":
        freeze(cutoff)
    store = Store(SLICE, read_only=True)
    try:
        for name in store.tables() & TABLES.keys():
            if store.db.execute(
                f'select 1 from "{name}" where available_date > ? limit 1', [cutoff]
            ).fetchone():
                raise ValueError("开发期物理切片含截止日以后的记录")
        if action == "prepare":
            old = Store(OLD, read_only=True)
            try:
                if old.snapshot(cutoff) != archive["data_hash"]:
                    raise ValueError("原始开发快照签名不符")
                compare_inputs(old, store, cutoff)
            finally:
                old.db.close()
            return
        checks = audit(store, cfg, OUT / "development_reaudit.md")
        if not all(ok for ok, _ in checks.values()):
            raise ValueError(f"开发期审计未通过 {checks}")
        market = build(store, cfg, cfg.backtest.dev_end)
        if market.sessions[-1].date() != cfg.backtest.dev_end:
            raise ValueError("开发期切片最后交易日有误")
        decisions = {"D0": archive["selected"], **archive["criteria"]}
        RUNS.mkdir(parents=True, exist_ok=True)
        path, _ = development(market, cfg, RUNS, expected_decisions=decisions)
        print(path, flush=True)
    finally:
        store.db.close()


if __name__ == "__main__":
    main()
