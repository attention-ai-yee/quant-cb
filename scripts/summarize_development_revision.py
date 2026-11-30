"""Publish the old/new comparison after the frozen D0–D7 check."""

import argparse
import csv
import json
from pathlib import Path

import pandas as pd
from revalidate_development import ORIGINAL, OUT, delta


def measured(m):
    r = m["runs"][m["selected"]]
    return [
        m["selected"],
        r["cagr"],
        r["max_drawdown"],
        r["cagr"] - m["b1_cagr"],
        m["excess_vs_b2"],
        m["runs"]["stress"]["cagr"],
        m["sensitivity_pass_count"],
        min(r["annual_returns"].values()),
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path)
    path = parser.parse_args().reference
    old, new = [json.loads(p.read_text(encoding="utf8")) for p in [ORIGINAL, path]]
    if (old["criteria"], old["selected"]) != (new["criteria"], new["selected"]):
        raise ValueError("D 项结论已改变，按要求停止")
    with (OUT / "development_portfolio_event_changes.csv").open(
        "w", newline="", encoding="utf-8-sig"
    ) as f:
        writer = csv.writer(f)
        writer.writerow(
            ["portfolio_ledger", "change", "code", "natural_key", "old", "new"]
        )
        changes = []
        for k in old["runs"]:
            for filename, field in [("events", "reason"), ("cashflows", "kind")]:
                frames = []
                keys = ["day", "ts_code", field]
                for m, root in [(old, ORIGINAL.parent), (new, path.parent)]:
                    data = pd.read_csv(
                        root / m["runs"][k]["run"] / (filename + ".csv")
                    ).rename(columns={"code": "ts_code"})
                    data.ts_code = data.ts_code.fillna("")
                    data["occurrence"] = data.groupby(keys, dropna=False).cumcount()
                    frames.append(data)
                changes.append(
                    delta(k + "/" + filename, [*keys, "occurrence"], *frames, writer)
                )
    pd.DataFrame(
        changes, columns=["ledger", "old", "new", "removed", "added", "modified"]
    ).to_csv(OUT / "development_portfolio_event_counts.csv", index=False)
    counts = pd.read_csv(OUT / "development_input_counts.csv")
    lines = [
        "# 开发期完整快照复核",
        "",
        "2019-01-02 至 2023-12-29，共 1,214 个交易日。策略参数、实际费率、压力测试和 D0–D7 阈值均沿用原登记。归档保留两份运行的完整结果。",
        "",
        f"[原开发期报告](../../{ORIGINAL.with_suffix('.md').as_posix()}) · [本次开发期报告](../../{path.with_suffix('.md').as_posix()})",
        "",
        "| 检验 | 原登记 | 新快照 | 新结论 |",
        "|---|---:|---:|---|",
    ]
    for i, (a, b) in enumerate(zip(measured(old), measured(new), strict=True)):
        fmt = str if i in (0, 6) else (lambda v: f"{v:.4%}")
        decision = (
            "选中 " + b
            if i == 0
            else ("通过" if new["criteria"]["D" + str(i)] else "未通过")
        )
        lines.append(f"| D{i} | {fmt(a)} | {fmt(b)} | {decision} |")
    lines += [
        "",
        "## 新旧数据与模拟事件",
        "",
        "比较所有参与哈希的规范化表（按主键与可用日截至开发期末），另比较推算后的年度票息日程。每行差异保留操作、自然键和新旧字段值。旧值和新值分列，可按券码筛选。表中只列有差异的数据集。",
        "",
        "| 表 | 原行数 | 新行数 | 删除 | 新增 | 修改 |",
        "|---|---:|---:|---:|---:|",
    ]
    for r in counts.itertuples():
        if r.removed + r.added + r.modified:
            lines.append(
                f"| {r.table} | {r.old_rows} | {r.new_rows} | {r.removed} | {r.added} | {r.modified} |"
            )
    lines += [
        "",
        "[所有输入差异](development_input_changes.csv) · [全表计数，含零差异](development_input_counts.csv) · [所有组合的事件及现金流差异](development_portfolio_event_changes.csv) · [分组合差异条数](development_portfolio_event_counts.csv)",
        "",
        f"原开发快照 `{old['data_hash']}`  ",
        f"完整快照的开发期切片 `{new['data_hash']}`  ",
        f"两次规范化配置 `{new['config_hash']}`",
    ]
    (OUT / "development_comparison.md").write_text(
        "\n".join(lines) + "\n", encoding="utf8"
    )


if __name__ == "__main__":
    main()
