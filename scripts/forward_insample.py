"""Historical engineering check for the signed-before-start phase-two implementation."""

import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from forward_engine import run_all
from forward_rules import calendar_signals

from forward_cb.models import SNAPSHOT, admission, bounded_config, score_dates
from quant_cb.config import load
from quant_cb.pit import build
from quant_cb.report import annual, drawdown
from quant_cb.store import Store

OUT = Path("docs/forward")


def history():
    cfg = load()
    end = pd.Timestamp(cfg.backtest.holdout_end)
    start = pd.Timestamp(cfg.backtest.dev_start)
    store = Store(Path("data/window_audit"), read_only=True)
    try:
        market = build(store, bounded_config(cfg, end), end.date())
        if market.snapshot != SNAPSHOT:
            raise ValueError("Wrong historical snapshot")
        # The next exchange session after the frozen Friday endpoint was Nov 30.
        # This calendar boundary reveals no later bond prices or outcomes.
        calendar = market.sessions.append(pd.DatetimeIndex(["2026-11-30"]))
        schedule = calendar_signals(calendar, start, end)
        first = min(schedule["weekly"])
        dates = sorted(schedule["monthly"] | {first})
        use_model = admission()["included"]
        scores = score_dates(store, market, cfg, dates) if use_model else None
    finally:
        store.db.close()
    output = run_all(
        market,
        cfg,
        start,
        end,
        calendar,
        scores,
        include_c3=use_model,
        first_signal=first,
    )
    return output


def report(result):
    distribution = result["random"]
    distribution.to_csv(OUT / "insample-random.csv", index=False)
    rows = []
    annual_returns = {}
    for label, account in result["accounts"].items():
        kind, amount = label.rsplit("-", 1)
        capital = int(amount[:-1]) * 1000
        nav = account.nav.set_index("day").nav
        trades = account.trades
        ret = annual(nav, capital)
        dd = -drawdown(nav, capital).min()
        freq = "weekly" if kind == "C1-W" else "monthly"
        paths = distribution[
            (distribution.capital == capital) & (distribution.frequency == freq)
        ]
        rows.append(
            [
                label,
                ret,
                dd,
                trades.amount.sum() / 2 / nav.mean() * 252 / len(nav),
                trades.fee.sum(),
                trades.slippage.sum(),
                100 * paths.cagr.le(ret).mean(),
                100 * paths.max_drawdown.le(dd).mean(),
                int(account.cashflows.amount_estimated.sum()),
            ]
        )
        begin = nav.shift(fill_value=capital).groupby(nav.index.year).first()
        annual_returns[label] = nav.groupby(nav.index.year).last() / begin - 1
    cols = [
        "账户",
        "年化收益",
        "最大回撤",
        "年化单边换手",
        "佣金（元）",
        "滑点（元）",
        "收益百分位",
        "回撤百分位",
        "结算金额估算次数",
    ]
    lines = [
        "# 第二阶段历史程序检查",
        "",
        "样本内结果，只用于检查程序和估算成本，不作为选择依据。",
        "",
        "2019-01-02 至 2026-11-27，两个本金版本均从空仓开始，2019-01-04 收盘首次发出建仓信号，下个交易日开盘执行。期间连续计价，不按年份或旧开发期边界重置现金。C3 使用在整个区间拟合的最终冻结模型，历史结果含样本内拟合。",
        "",
        "年化收益按 252 个交易日折算。单边换手以买卖金额合计除以二、再除以日均资产并年化；佣金、滑点为全期实际模拟成本。百分位是同本金、同频率的 1,000 个固定种子组合中指标小于等于该值的比例；回撤以损失幅度计，百分位越低回撤越浅。B1、B2 展示与月度随机对照的描述性位置。",
        "",
        "| " + " | ".join(cols) + " |",
        "|" + "|".join(["---"] * len(cols)) + "|",
    ]
    for lab, r, d, t, c, s, pr, pd_, est in rows:
        lines.append(
            f"| {lab} | {r:.2%} | {d:.2%} | {t:.2%} | {c:,.2f} | {s:,.2f} | P{pr:.1f} | P{pd_:.1f} | {est} |"
        )
    lines.extend(
        [
            "",
            "## 年度收益",
            "",
            "2026 年截至 11 月 27 日。",
            "",
            "| 账户 | "
            + " | ".join(str(y) for y in annual_returns[rows[0][0]].index)
            + " |",
            "|---|" + "---:|" * len(annual_returns[rows[0][0]]),
        ]
    )
    for lab, y in annual_returns.items():
        lines.append("| " + lab + " | " + " | ".join(f"{v:.2%}" for v in y) + " |")
    lines.extend(
        [
            "",
            "## 低价信号的期限",
            "",
            "每个原信号日以负收盘价打分，分开衡量第 1、2、3、4 周的可实现开盘至开盘收益。使用原信号日合格池，包含税后票息和期间结算，越过截止日的标签截尾。",
            "",
            "| 后续周 | 可测周 | 平均 Rank IC | 正值周 | 正值占比 |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for r in pd.read_csv(OUT / "price-ic-by-week.csv").itertuples():
        lines.append(
            f"| {r.horizon} | {r.valid_weeks} | {r.mean_ic:.5f} | {r.positive_weeks} | {r.positive_share:.2%} |"
        )
    lines.extend(
        [
            "",
            "[4,000 个随机账户结果](insample-random.csv) · [价格信号各周明细](price-ic-weekly.csv) · [设计](design.md)",
        ]
    )
    (OUT / "insample-check.md").write_text("\n".join(lines) + "\n", encoding="utf8")
    print("Historical portfolios and random controls completed", flush=True)


if __name__ == "__main__":
    report(history())
