"""Check prospective data availability. Evaluation requires an explicit, offline invocation."""

import argparse
import json
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

from forward_cb.state import active_state
from quant_cb.config import load
from quant_cb.model_v2 import model_digest

from .books import Books, independent_output, read, sealed_days, sha
from .diagnostics import (
    TEST_WEEKS,
    TRAIN_WEEKS,
    WEEKS_REQUIRED,
    evaluate,
    feature_contributions,
    weight_study,
)
from .samples import START, from_books, labels

MODEL = "4d3f24f3aeeb4462169bffcea727f3c1c1450f4138225dc36576c513b22c6cfd"
CONFIG = "51249b88507619f6e033c1885ad67f703f04578b34c951926e66c01ee88ce7a8"
MODEL_DIR = Path("artifacts/forward/c3")
VERSION = 1


def readiness(canonical, through=None):
    state = active_state(canonical)
    root = state / "forward-v1/days"
    days = sealed_days(root, through, START)
    weeks = []
    for d in days:
        meta = read(root / d / "meta.json")
        if meta["day"] != d or type(meta["week_end"]) is not bool:
            raise ValueError(f"{d} 日账元数据错位")
        if meta["week_end"]:
            weeks.append(d)
    # The last completed week's exit requires one subsequent observed trading day.
    closed = sum(w < days[-1] for w in weeks)
    return {
        "first_allowed": str(START),
        "last": days[-1] if days else None,
        "days": len(days),
        "weeks": len(weeks),
        "weeks_with_next_open": closed,
        "required_weeks": WEEKS_REQUIRED,
        "missing_weeks": max(0, WEEKS_REQUIRED - closed),
        "calendar_ready": closed >= WEEKS_REQUIRED,
    }


def frozen_booster(cfg):
    from lightgbm import Booster

    md = read(MODEL_DIR / "training.json")
    path = MODEL_DIR / "model.txt"
    features = [v for values in cfg.model_v2["features"].values() for v in values]
    if (
        sha(path) != MODEL
        or md["model_sha256"] != MODEL
        or md["model_config_sha256"] != CONFIG
        or model_digest(cfg.model_v2) != CONFIG
        or md["features"] != features
    ):
        raise ValueError("冻结的 C3 模型、配置或特征清单不符")
    return Booster(model_file=str(path))


def diagnostics(archive, cfg, booster):
    outcomes = labels(archive, cfg)
    reports = evaluate(archive, outcomes)
    reports["labels"] = outcomes.reset_index()
    reports["coverage"] = (
        outcomes.groupby(["task", "reason"]).size().rename("count").reset_index()
    )
    reports.update(feature_contributions(archive, booster))
    reports.update(weight_study(archive))
    return reports


def fmt(number, pattern=".4f"):
    return "—" if pd.isna(number) else format(number, pattern)


def render(meta, tables):
    lines = [
        "# 下一轮研究观察",
        "",
        f"信号日范围 {meta['first']} 至 {meta['through']}。样本按当时可见信息构建。独立研究，不参与签署账户决策。",
        f"至少 {TRAIN_WEEKS} 个已成熟训练周。每周向前扩展，模型只使用标签全部可见时间早于该周信号日的截面。少于 {TEST_WEEKS} 个有效验证周时仅列样本数，不下结论。",
        "",
        "## 多周期排序和市场状态",
        "",
        "收益为次日开盘到目标周末后首个可执行开盘的累计单券收益，含税后票息和终止结算，不含交易成本。下表为各周秩相关系数的等权统计。",
        "",
        "| 任务 | 市场状态 | 可评估周 / 日历周 | 平均 Rank IC | 正值周占比 |",
        "|---|---|---:|---:|---:|",
    ]
    result = tables["summary"]
    for r in result[result.task.ne("credit_20d")].itertuples():
        ic, positive = (
            (fmt(r.mean_ic), fmt(r.positive_share, ".1%"))
            if r.sufficient
            else ("—", "—")
        )
        lines.append(
            f"| {r.task} | {r.regime} | {r.usable_weeks} / {r.eligible_weeks} | {ic} | {positive} |"
        )
    credit = result[result.task.eq("credit_20d") & result.regime.eq("all")].iloc[0]
    lines.extend(
        [
            "",
            "## 未来 20 个交易日的评级下调或确认违约",
            "",
            f"有效验证 {credit.usable_weeks}/{credit.eligible_weeks} 周，其中正负样本均有的周数为 {credit.mixed_weeks}。",
        ]
    )
    if credit.sufficient:
        lines.append(
            f"模型 Brier 分数 {fmt(credit.brier, '.6f')}，仅用训练期事件比率的 Brier 分数 {fmt(credit.base_brier, '.6f')}。正负样本均有的周平均精确率 AP 为 {fmt(credit.average_precision)}。"
        )
    else:
        lines.append("事件或有效周不足，无法据此判断预测能力。")
    lines.extend(
        [
            "",
            "## 固定持仓的风险与仓位诊断",
            "",
            "仅用月末已持有的 C1 券和过去 60 个交易日的价格波动，权重可分割。结果是风险估计，不包含交易指令、成本或后续收益。",
            "",
            "| 月末 | 账户 | 状态 | 实际仓位 | 约束内可行仓位 | 原日波动 | 同仓位最低日波动 |",
            "|---|---|---|---:|---:|---:|---:|",
        ]
    )
    for r in tables["risk"].itertuples():
        lines.append(
            f"| {r.day.date()} | {r.account} | {r.status} | {fmt(r.invested, '.2%')} | {fmt(r.feasible, '.2%')} | {fmt(r.vol_actual, '.3%')} | {fmt(r.vol_fixed, '.3%')} |"
        )
    error = tables["score-contributions"].residual.abs().max()
    lines.extend(
        [
            "",
            "## 冻结模型打分的特征贡献",
            "",
            f"基准项加各项贡献与已封存打分的最大偏差 {error:.3g}。这反映打分来源，不表示对账户损益的因果影响。",
            "",
            "| 特征 | 平均绝对贡献 | 平均有符号贡献 | 正贡献占比 |",
            "|---|---:|---:|---:|",
        ]
    )
    for r in tables["score-drivers"].itertuples():
        lines.append(
            f"| {r.feature} | {r.mean_absolute:.6f} | {r.mean:+.6f} | {r.positive_share:.1%} |"
        )
    lines.extend(
        ["", "## 标签覆盖与缺失", "", "| 任务 | 原因 | 行数 |", "|---|---|---:|"]
    )
    for r in tables["coverage"].itertuples():
        lines.append(f"| {r.task} | {r.reason} | {r.count} |")
    lines.extend(["", f"输入摘要 \x60{meta['source_sha256']}\x60。", ""])
    return "\n".join(lines)


def run(canonical, directory, through=None):
    status = readiness(canonical, through)
    if not status["calendar_ready"]:
        raise ValueError(
            f"新数据不足，已有 {status['weeks_with_next_open']}/{WEEKS_REQUIRED} 个周末后开盘。未训练、打分或生成结果"
        )
    books = Books(canonical, through or status["last"], start=START)
    target = independent_output(
        canonical, directory / books.revision / f"study-v{VERSION}" / books.days[-1]
    )
    if target.exists():
        raise FileExistsError("研究档案已存在，请保留原档")
    cfg = load()
    booster = frozen_booster(cfg)
    archive = from_books(books, cfg)
    tables = diagnostics(archive, cfg, booster)
    meta = {
        "version": VERSION,
        "first": books.days[0],
        "through": books.days[-1],
        "revision": books.revision,
        "calendar": status,
        "model_sha256": MODEL,
        "config_sha256": CONFIG,
        "source_sha256": books.fingerprint(books.days[-1]),
        "source_files": {p.name: sha(p) for p in Path(__file__).parent.glob("*.py")},
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as tmp:
        draft = Path(tmp) / "study"
        draft.mkdir()
        for name, frame in tables.items():
            frame.to_csv(draft / (name + ".csv"), index=False, lineterminator="\n")
        (draft / "report.md").write_text(
            render(meta, tables), encoding="utf8", newline="\n"
        )
        meta["files"] = {p.name: sha(p) for p in draft.iterdir()}
        (draft / "manifest.json").write_text(
            json.dumps(meta, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
            encoding="utf8",
            newline="\n",
        )
        if active_state(canonical) != books.state:
            raise ValueError("活动版本已切换，请重新核实")
        draft.rename(target)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, default=Path("/var/lib/quant-cb"))
    parser.add_argument("--through", type=date.fromisoformat)
    parser.add_argument(
        "--evaluate",
        action="store_true",
        help="Run prospective research in an independent output directory",
    )
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.evaluate != (args.output is not None):
        parser.error("评估必须同时指定 --evaluate 和 --output")
    if args.evaluate:
        try:
            print(run(args.base, args.output, args.through))
        except ValueError as exc:
            parser.error(str(exc))
    else:
        print(
            json.dumps(readiness(args.base, args.through), ensure_ascii=False, indent=2)
        )


if __name__ == "__main__":
    main()
