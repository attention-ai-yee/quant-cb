"""Read-only monthly attribution of booked paper portfolios. All amounts in CNY."""

import argparse
import json
import math
from collections import defaultdict
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from quant_cb.config import load

from .books import ACCOUNTS, Books, independent_output, read, records, sha

COLUMNS = (
    "price",
    "coupon",
    "terminal",
    "commission",
    "slippage",
    "net",
    "amount",
    "min_fee_addition",
)
VERSION = 1


def close_enough(actual, expected, where):
    if not math.isclose(actual, expected, rel_tol=1e-11, abs_tol=1e-6):
        raise ValueError(f"{where} 损益无法与日账核对，误差 {actual - expected:.9f}")


def decompose(begin, end, buy, sell, fee, slip, coupon, redemption, settled):
    """Trade amounts already include slippage. Add it back once to show a gross breakdown."""
    movement = end - begin + sell - buy + slip
    price, terminal = (0.0, movement + redemption) if settled else (movement, 0.0)
    net = price + terminal + coupon - fee - slip
    return {
        "price": price,
        "terminal": terminal,
        "coupon": coupon,
        "commission": fee,
        "slippage": slip,
        "net": net,
        "amount": buy + sell,
    }


def group_rows(folder, name):
    out = defaultdict(list)
    for row in records(folder / (name + ".csv")):
        if row["day"] != folder.name or row["account"] not in ACCOUNTS:
            raise ValueError(f"{folder.name} {name} 出现未知账户或日期")
        out[(row["account"], row["code"])].append(row)
    return out


def capital(name):
    return int(name.rsplit("-", 1)[1].removesuffix("k")) * 1000


def month_ledger(books, month):
    dates = [d for d in books.days if d[:7] == month]
    if not dates:
        raise ValueError(f"{month} 无可分析日账")
    left = books.days.index(dates[0])
    before = books.days[left - 1] if left else None
    prior = books.accounts(before) if before else {}
    holdings = group_rows(books.folder(before), "holdings") if before else {}
    start = {
        name: float(prior[name]["nav"]) if prior else capital(name) for name in ACCOUNTS
    }
    rates = load().execution.commission_rate
    by_bond = []
    daily = []
    signals = {}
    monthly = None
    for d in reversed(books.days[:left]):
        if d == books.days[0] or books.meta[d]["month_end"]:
            monthly = d
            break
    last_info = {}
    for day in dates:
        if monthly and monthly not in signals:
            signals[monthly] = books.filter(monthly)
        rejected = signals[monthly][0] if monthly else set()
        folder = books.folder(day)
        accounts = books.accounts(day)
        marks = group_rows(folder, "holdings")
        trades = group_rows(folder, "trades")
        flows = group_rows(folder, "cashflows")
        panel = books.panel(day, ["name", "industry", "issuer"])
        last_info.update(panel.to_dict("index"))
        keys = sorted(set(holdings) | set(marks) | set(trades) | set(flows))
        existing = defaultdict(list)
        for a, c in keys:
            existing[a].append(c)
        for account in ACCOUNTS:
            prev_nav = float(prior[account]["nav"]) if prior else start[account]
            nav = float(accounts[account]["nav"])
            cash = float(accounts[account]["cash"])
            if not np.isfinite([prev_nav, nav, cash]).all() or min(prev_nav, nav) <= 0:
                raise ValueError(f"{day} {account} 无效资产")
            codes = existing[account]
            nav_at_mark = cash
            weights = defaultdict(float)
            values = []
            for code in codes:
                pair = account, code
                old = holdings.get(pair, [])
                new = marks.get(pair, [])
                if len(old) > 1 or len(new) > 1:
                    raise ValueError(f"{day} {pair} 重复持仓")
                begin = float(old[0]["value"]) if old else 0.0
                end = float(new[0]["value"]) if new else 0.0
                fills = trades.get(pair, [])
                payments = flows.get(pair, [])
                if any(t["side"] not in ("sell", "buy") for t in fills):
                    raise ValueError("交易方向错误")
                buy = sum(float(r["amount"]) for r in fills if r["side"] == "buy")
                sell = sum(float(r["amount"]) for r in fills if r["side"] == "sell")
                fee = sum(float(r["fee"]) for r in fills)
                extra = sum(
                    max(0.0, float(r["fee"]) - rates[code[-2:]] * float(r["amount"]))
                    for r in fills
                )
                slip = sum(float(r["slippage"]) for r in fills)
                coupon = sum(
                    float(r["amount"]) for r in payments if r["kind"] == "coupon"
                )
                terminal = [r for r in payments if r["kind"] != "coupon"]
                if len(terminal) > 1 or (terminal and new):
                    raise ValueError(f"{day} {code} 重复清偿或已结算仍有持仓")
                redemption = sum(float(r["amount"]) for r in terminal)
                parts = decompose(
                    begin, end, buy, sell, fee, slip, coupon, redemption, bool(terminal)
                )
                desc = last_info.get(code, {})
                industry = desc.get("industry")
                industry = "未分类" if pd.isna(industry) else str(industry)
                weights[industry] += end / nav
                nav_at_mark += end
                values.append(parts["net"])
                by_bond.append(
                    dict(
                        day=day,
                        account=account,
                        code=code,
                        name=desc.get("name") or code,
                        industry=industry,
                        begin=begin,
                        end=end,
                        weight=end / nav,
                        daily_contribution=parts["net"] / prev_nav,
                        contribution=parts["net"] / start[account],
                        filter_signal=monthly,
                        rejected=code in rejected,
                        fills=len(fills),
                        min_fee_addition=extra,
                        **parts,
                    )
                )
            index = account.startswith("B1-")
            if not index:
                if int(accounts[account]["count"]) != sum(
                    1 for k in marks if k[0] == account
                ):
                    raise ValueError(f"{day} {account} 持仓数与日账不符")
                close_enough(sum(values), nav - prev_nav, f"{day} {account}")
                close_enough(nav_at_mark, nav, f"{day} {account} 资产")
            elif codes:
                raise ValueError("B1 不应出现证券流水")
            invested = 1 - cash / nav if not index else 1.0
            positive = {k: v for k, v in weights.items() if v > 0}
            top = max(positive, key=positive.get) if positive else ""
            daily.append(
                {
                    "day": day,
                    "account": account,
                    "previous": prev_nav,
                    "nav": nav,
                    "net": nav - prev_nav,
                    "daily_return": nav / prev_nav - 1,
                    "invested": invested,
                    "cash": cash,
                    "count": int(accounts[account]["count"]),
                    "top_industry": top,
                    "top_industry_weight": positive.get(top, 0.0),
                    "industry_hhi": sum((w / invested) ** 2 for w in positive.values())
                    if invested > 1e-12
                    else 0.0,
                    "missed_open": books.meta[day].get("missed_open", False),
                }
            )
        if books.meta[day]["month_end"] or day == books.days[0]:
            monthly = day
        prior, holdings = accounts, marks
    columns = [
        "day",
        "account",
        "code",
        "name",
        "industry",
        "begin",
        "end",
        "weight",
        "daily_contribution",
        "contribution",
        "filter_signal",
        "rejected",
        "fills",
        *COLUMNS,
    ]
    return pd.DataFrame(by_bond, columns=columns), pd.DataFrame(daily), signals


def risk_table(bonds, daily):
    """Euler contributions to observed volatility. Negative diversification contributions are valid."""
    cols = [
        "code",
        "name",
        "account",
        "net",
        "contribution",
        "peak_weight",
        "worst_day",
        "worst_day_contribution",
        "drawdown_loss",
        "variance_share",
    ]
    if bonds.empty:
        return pd.DataFrame(columns=cols)
    timeline = daily.set_index("day")
    contributions = (
        bonds.pivot(index="day", columns="code", values="daily_contribution")
        .reindex(timeline.index)
        .fillna(0.0)
    )
    portfolio = timeline.daily_return
    if not np.allclose(contributions.sum(axis=1), portfolio, atol=1e-10, rtol=0):
        raise ValueError("单券日收益贡献不守恒")
    shares = pd.Series(np.nan, index=contributions.columns)
    if len(portfolio) >= 20 and portfolio.var() > 1e-15:
        shares = (
            contributions.sub(contributions.mean())
            .mul(portfolio - portfolio.mean(), axis=0)
            .sum()
            / ((portfolio - portfolio.mean()) ** 2).sum()
        )
        close_enough(shares.sum(), 1, "方差贡献")
    nav = np.r_[timeline.previous.iloc[0], timeline.nav.to_numpy()]
    decline = 1 - nav / np.maximum.accumulate(nav)
    trough = int(np.argmax(decline))
    peak = int(np.argmax(nav[: trough + 1]))
    falling = timeline.index[peak:trough]
    losses = -bonds.loc[bonds.day.isin(falling)].groupby("code").net.sum() / nav[peak]
    close_enough(losses.sum(), decline[trough], "回撤分解")
    summary = bonds.groupby("code").agg(
        name=("name", "last"),
        account=("account", "first"),
        net=("net", "sum"),
        contribution=("contribution", "sum"),
        peak_weight=("weight", "max"),
    )
    worst = portfolio.idxmin()
    summary["worst_day"] = worst
    summary["worst_day_contribution"] = contributions.loc[worst]
    summary["drawdown_loss"] = losses.reindex(summary.index).fillna(0)
    summary["variance_share"] = shares
    return summary.reset_index()[cols]


def pair_table(bonds, daily, candidate, baseline):
    lhs = daily[daily.account == candidate].set_index("day")
    rhs = daily[daily.account == baseline].set_index("day")
    start_l = lhs.previous.iloc[0]
    start_r = rhs.previous.iloc[0]
    index = ["day", "code"]
    a = bonds[bonds.account == candidate].set_index(index)
    b = bonds[bonds.account == baseline].set_index(index)
    keys = a.index.union(b.index)
    rows = []
    overlap = []
    for day in lhs.index:
        x = (
            a.xs(day)
            if day in a.index.get_level_values("day")
            else a.iloc[:0].droplevel("day")
        )
        y = (
            b.xs(day)
            if day in b.index.get_level_values("day")
            else b.iloc[:0].droplevel("day")
        )
        x = x[x.weight.gt(0)].weight
        y = y[y.weight.gt(0)].weight
        owned = x.index.union(y.index)
        if len(owned):
            overlap.append(
                {
                    "day": day,
                    "candidate": candidate,
                    "baseline": baseline,
                    "common": len(x.index.intersection(y.index)),
                    "union": len(owned),
                    "jaccard": len(x.index.intersection(y.index)) / len(owned),
                    "weight_overlap": float(
                        np.minimum(
                            x.reindex(owned, fill_value=0),
                            y.reindex(owned, fill_value=0),
                        ).sum()
                    ),
                }
            )
    for key in keys:
        day, code = key
        x = a.loc[key] if key in a.index else None
        y = b.loc[key] if key in b.index else None
        desc = x if x is not None else y
        if x is not None and y is not None:
            reason = "shared"
        elif x is not None:
            reason = "candidate_only"
        elif candidate.startswith("C3-") and y.rejected:
            reason = "filtered"
        else:
            reason = "baseline_only"

        def delta(column, x=x, y=y):
            return (float(x[column]) / start_l if x is not None else 0.0) - (
                float(y[column]) / start_r if y is not None else 0.0
            )

        values = {
            name: delta(name)
            for name in ("price", "coupon", "terminal", "commission", "slippage", "net")
        }
        rows.append(
            dict(
                day=day,
                candidate=candidate,
                baseline=baseline,
                code=code,
                name=desc["name"],
                signal=desc.filter_signal,
                reason=reason,
                **values,
            )
        )
    difference = lhs.nav.iloc[-1] / start_l - rhs.nav.iloc[-1] / start_r
    close_enough(sum(r["net"] for r in rows), difference, candidate + " 相对贡献")
    return rows, overlap


def random_distribution(books, first, last):
    def read_random(day):
        df = pd.read_csv(books.folder(day) / "random.csv")
        df = df.set_index(["capital", "frequency", "seed"], verify_integrity=True)
        if len(df) != 4000 or not np.isfinite(df.nav).all() or (df.nav <= 0).any():
            raise ValueError(f"{day} 随机对照不完整")
        return df.nav

    at = books.days.index(first)
    current = read_random(last)
    prior = (
        read_random(books.days[at - 1])
        if at
        else current.index.get_level_values("capital").to_numpy()
    )
    r = current / prior - 1
    if not np.isfinite(r).all():
        raise ValueError("随机账户在两个时间点无法对齐")
    return r.sort_index()


def summarize(books, month):
    bonds, daily, signals = month_ledger(books, month)
    first, last = daily.day.iloc[0], daily.day.iloc[-1]
    distributions = random_distribution(books, first, last)
    metrics = []
    risks = []
    for name, steps in daily.groupby("account", sort=False):
        assets = bonds[bonds.account.eq(name)]
        start = steps.previous.iloc[0]
        change = steps.nav.iloc[-1] / start - 1
        is_index = name.startswith("B1-")
        stats = {k: float(assets[k].sum()) for k in COLUMNS}
        if name.startswith("B2-") and abs(stats["min_fee_addition"]) < 1e-8:
            stats["min_fee_addition"] = 0.0
        if is_index:
            stats.update(
                net=steps.nav.iloc[-1] - start, price=steps.nav.iloc[-1] - start
            )
        close_enough(
            stats["price"]
            + stats["terminal"]
            + stats["coupon"]
            - stats["commission"]
            - stats["slippage"],
            stats["net"],
            name + " 分解",
        )
        close_enough(stats["net"], change * start, name + " 总收益")
        var = risk_table(assets, steps)
        if not var.empty:
            risks.append(var)
        freq = "weekly" if name.startswith("C1-W") else "monthly"
        selected = distributions.loc[(capital(name), freq)]
        if set(selected.index) != set(range(1, 1001)):
            raise ValueError("随机账户种子不完整")
        worst = steps.loc[steps.top_industry_weight.idxmax()]
        metrics.append(
            dict(
                account=name,
                begin=start,
                nav=steps.nav.iloc[-1],
                return_rate=change,
                gross_rate=change + (stats["commission"] + stats["slippage"]) / start,
                cost_rate=(stats["commission"] + stats["slippage"]) / start,
                turnover=stats["amount"] / 2 / steps.nav.mean(),
                invested=steps.invested.mean(),
                invested_nonempty=steps.loc[steps["count"].gt(0), "invested"].mean(),
                mean_industry_hhi=steps.loc[
                    steps["count"].gt(0), "industry_hhi"
                ].mean(),
                peak_industry=worst.top_industry,
                peak_industry_weight=worst.top_industry_weight,
                peak_bond_weight=assets.weight.max() if len(assets) else 0.0,
                fills=int(assets.fills.sum()),
                monthly_percentile=100 * selected.le(change).mean(),
                **stats,
            )
        )
    metrics = pd.DataFrame(metrics).set_index("account")
    for name in metrics.index:
        for peer in ("B1", "B2"):
            metrics.loc[name, "excess_" + peer] = (
                metrics.loc[name, "return_rate"]
                - metrics.at[f"{peer}-{capital(name) // 1000}k", "return_rate"]
            )
    pairs = []
    intersections = []
    for n in (20, 40):
        for kind in ("C3", "C1-W"):
            rows, overlap = pair_table(bonds, daily, f"{kind}-{n}k", f"C1-{n}k")
            pairs.extend(rows)
            intersections.extend(overlap)
    industries = (
        bonds.groupby(["account", "industry"])[
            ["net", "contribution", "commission", "slippage"]
        ]
        .sum()
        .reset_index()
    )
    description = {
        "first": first,
        "through": last,
        "sessions": daily.day.nunique(),
        "month_end": bool(books.meta[last]["month_end"]),
        "revision": books.revision,
        "source_sha256": books.fingerprint(last),
        "monthly_filters": {
            d: {"eligible": v[1], "rejected": sorted(v[0])} for d, v in signals.items()
        },
    }
    return description, {
        "metrics": metrics.reset_index(),
        "daily": daily,
        "bonds": bonds,
        "industries": industries,
        "positions": pd.concat(risks, ignore_index=True)
        if risks
        else risk_table(bonds, daily),
        "pair-contributions": pd.DataFrame(
            pairs,
            columns=[
                "day",
                "candidate",
                "baseline",
                "code",
                "name",
                "signal",
                "reason",
                "price",
                "coupon",
                "terminal",
                "commission",
                "slippage",
                "net",
            ],
        ),
        "overlap": pd.DataFrame(
            intersections,
            columns=[
                "day",
                "candidate",
                "baseline",
                "common",
                "union",
                "jaccard",
                "weight_overlap",
            ],
        ),
    }


def fmt(value, pattern=".2%"):
    return "—" if pd.isna(value) else format(value, pattern)


def comparative(tables):
    metrics = tables["metrics"].set_index("account")
    pairs = tables["pair-contributions"]
    overlap = tables["overlap"]
    rows = []
    for cap in (20, 40):
        for kind in ("C3", "C1-W"):
            a, b = f"{kind}-{cap}k", f"C1-{cap}k"
            x, y = metrics.loc[a], metrics.loc[b]
            components = pairs[pairs.candidate.eq(a)]
            cross = overlap[overlap.candidate.eq(a)]
            filtered = (
                components[components.reason.eq("filtered")].groupby("code").net.sum()
            )
            saved = filtered[filtered.gt(0)].sum()
            forgone = filtered[filtered.lt(0)].sum()
            deltas = components.groupby("reason").net.sum().to_dict()
            premium = x.return_rate - y.return_rate
            close_enough(sum(deltas.values()), premium, a + " 净收益差")
            delta_gross = x.gross_rate - y.gross_rate
            delta_cost = x.cost_rate - y.cost_rate
            close_enough(delta_gross - delta_cost, premium, a + " 成本分解")
            rows.append(
                {
                    "candidate": a,
                    "baseline": b,
                    "both_days": len(cross),
                    "overlap": cross.jaccard.mean(),
                    "weight_overlap": cross.weight_overlap.mean(),
                    "gross_difference": delta_gross,
                    "cost_difference": delta_cost,
                    "difference": premium,
                    "net_yuan_difference": x.net - y.net,
                    "turnover_difference": x.turnover - y.turnover,
                    "commission_difference": x.commission - y.commission,
                    "slip_difference": x.slippage - y.slippage,
                    "avoided_loss": saved,
                    "missed_profit": forgone,
                    "substitutes": deltas.get("candidate_only", 0),
                    "shared": deltas.get("shared", 0),
                    "other": deltas.get("baseline_only", 0),
                }
            )
    return pd.DataFrame(rows)


def render(meta, tables):
    metrics = tables["metrics"]
    mode = "月末" if meta["month_end"] else "月中观察"
    lines = [
        f"# 可转债前向模拟归因 · {meta['through'][:7]}（{mode}）",
        "",
        f"{meta['first']} 至 {meta['through']}，共 {meta['sessions']} 个交易日。活动版本 \x60{meta['revision']}\x60。",
        "仅分析已封存的模拟成交、现金流和持仓。未执行挂单不计入成交，不作候选评选或启用判定。",
        "",
        "## 钱从哪里来",
        "",
        "金额单位为元。价格损益已还原交易滑点，净损益扣除佣金和滑点各一次。终止损益含结算到账和相应持仓账面价值转出。B1 只计指数变动。",
        "",
        "| 账户 | 价格 | 票息 | 终止损益 | 佣金 | 滑点 | 净损益 | 期间收益 | 比 B1 多（点） | 比 B2 多（点） |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in metrics.itertuples():
        lines.append(
            f"| {r.account} | {r.price:+.2f} | {r.coupon:.2f} | {r.terminal:+.2f} | {r.commission:.2f} | {r.slippage:.2f} | {r.net:+.2f} | {r.return_rate:+.3%} | {100 * r.excess_B1:+.3f} | {100 * r.excess_B2:+.3f} |"
        )
    lines.extend(["", "## C3 模型过滤与 C1 的差异", ""])
    for signal, info in meta["monthly_filters"].items():
        lines.append(
            f"- {signal} 调仓时合格 {info['eligible']} 只，按归档分数标记末尾 {len(info['rejected'])} 只。"
        )
    lines.extend(
        [
            "",
            "比较按对应账户月初资产折算，单位为百分点。被过滤券按整段单券净贡献分成避损和错过收益。独有券包含替补和旧持仓延续，共同券一栏包含手数及成交时点差异。分解反映实际持仓差异，不能单独证明模型的因果效果。",
            "",
            "| 账户 | 持仓重叠 | 避损 | 错过收益 | C3 独有 | 共同券 | C1 其他 | 净差 | 损益差（元） |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    comparison = tables["comparisons"]
    for r in comparison[comparison.candidate.str.startswith("C3-")].itertuples():
        lines.append(
            f"| {r.candidate} | {fmt(r.overlap)} | {100 * r.avoided_loss:+.4f} | {100 * r.missed_profit:+.4f} | {100 * r.substitutes:+.4f} | {100 * r.shared:+.4f} | {100 * r.other:+.4f} | {100 * r.difference:+.4f} | {r.net_yuan_difference:+.2f} |"
        )
    lines.extend(
        ["", "持仓重叠按每日两账户共同持券数除以并集只数，再对非空日取均值。", ""]
    )
    diffs = tables["pair-contributions"]
    filtered = diffs[
        diffs.candidate.str.startswith("C3-")
        & diffs.reason.isin(["candidate_only", "filtered"])
    ]
    if not filtered.empty:
        lines.extend(
            ["| 账户 | 贡献分类 | 券 | 对相对收益贡献（点） |", "|---|---|---|---:|"]
        )
        grouped = filtered.groupby(
            ["candidate", "reason", "code", "name"], as_index=False
        ).net.sum()
        for r in (
            grouped.sort_values("net", key=lambda s: s.abs(), ascending=False)
            .head(20)
            .itertuples()
        ):
            title = "被过滤" if r.reason == "filtered" else "C3 独有"
            lines.append(
                f"| {r.candidate} | {title} | {r.name} {r.code} | {100 * r.net:+.4f} |"
            )
    lines.extend(
        [
            "",
            "## 周调仓相对月调仓",
            "",
            "| 对照 | 多付佣金（元） | 多付滑点（元） | 单边换手差（点） | 毛收益差（点） | 成本率差（点） | 净收益差（点） |",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for r in comparison[comparison.candidate.str.startswith("C1-W")].itertuples():
        lines.append(
            f"| {r.candidate} − {r.baseline} | {r.commission_difference:+.2f} | {r.slip_difference:+.2f} | {100 * r.turnover_difference:+.3f} | {100 * r.gross_difference:+.4f} | {100 * r.cost_difference:+.4f} | {100 * r.difference:+.4f} |"
        )
    lines.extend(
        [
            "",
            "换手为双边成交额除以两倍日均资产，未年化。成本率分母为月初资产，净收益差等于毛收益差减成本率差。",
            "",
            "## 仓位、行业和单券风险",
            "",
            "| 账户 | 全期资金利用率 | 有仓日利用率 | 最高行业权重 | 行业 HHI | 最高单券权重 | 换手 | 最低佣金增量（元） |",
            "|---|---:|---:|---|---:|---:|---:|---:|",
        ]
    )
    for r in metrics.itertuples():
        if r.account.startswith("B1"):
            continue
        lines.append(
            f"| {r.account} | {r.invested:.2%} | {fmt(r.invested_nonempty)} | {r.peak_industry} {r.peak_industry_weight:.2%} | {fmt(r.mean_industry_hhi, '.3f')} | {r.peak_bond_weight:.2%} | {r.turnover:.2%} | {r.min_fee_addition:.2f} |"
        )
    lines.extend(
        [
            "",
            "资金利用率、单券及行业权重按每日收盘资产计算。行业 HHI 为持仓市值中各行业占比的平方和，取有仓日均值。最低佣金增量为真实佣金超过纯比例收费的部分。",
            "",
            "| 账户 | 期间最大正贡献 | 期间最大负贡献 | 回撤期最大拖累 | 最大方差贡献 |",
            "|---|---|---|---|---|",
        ]
    )
    for account, part in tables["positions"].groupby("account", sort=False):

        def leader(field, positive=True, part=part):
            valid = part[part[field].gt(0) if positive else part[field].lt(0)]
            if valid.empty:
                return "—"
            found = valid.loc[valid[field].abs().idxmax()]
            value = found[field]
            return (
                f"{found['name']} {value:.1%}"
                if field == "variance_share"
                else f"{found['name']} {100 * value:+.3f} 点"
            )

        lines.append(
            f"| {account} | {leader('contribution')} | {leader('contribution', False)} | {leader('drawdown_loss')} | {leader('variance_share')} |"
        )
    lines.extend(
        [
            "",
            "回撤拖累按本月峰值至谷底的单券净亏损除以峰值资产，正数表示拖累。方差贡献按单券日损益贡献与账户日收益的协方差除以账户日收益方差，可为负。少于 20 个交易日或几乎没有波动时不估算方差贡献。",
        ]
    )
    if meta["sessions"] < 20:
        lines.extend(
            ["", "样本尚短，当前只报告已发生的损益和风险暴露，不据此判断策略优劣。"]
        )
    lines.extend(["", f"输入摘要 \x60{meta['source_sha256']}\x60。", ""])
    return "\n".join(lines)


def create(books, month, directory):
    last = max(d for d in books.days if d[:7] == month)
    target = independent_output(
        books.canonical, directory / books.revision / month / last
    )
    if target.is_dir():
        info = read(target / "manifest.json")
        if (
            info["through"] != last
            or info["revision"] != books.revision
            or info["source_sha256"] != books.fingerprint(last)
            or info["version"] != VERSION
            or info["files"]
            != {p.name: sha(p) for p in target.iterdir() if p.name != "manifest.json"}
        ):
            raise ValueError("观察报告的输入或输出已变更，须保留旧版并生成新版本")
        return target
    meta, tables = summarize(books, month)
    tables["comparisons"] = comparative(tables)
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as tmp:
        draft = Path(tmp) / "attribution"
        draft.mkdir()
        for name, table in tables.items():
            table.to_csv(draft / (name + ".csv"), index=False, lineterminator="\n")
        (draft / "report.md").write_text(
            render(meta, tables), encoding="utf8", newline="\n"
        )
        meta.update(version=VERSION, files={p.name: sha(p) for p in draft.iterdir()})
        (draft / "manifest.json").write_text(
            json.dumps(meta, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf8",
            newline="\n",
        )
        draft.rename(target)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, default=Path("/var/lib/quant-cb"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--through", type=date.fromisoformat)
    args = parser.parse_args()
    books = Books(args.base, args.through)
    for month in sorted({day[:7] for day in books.days}):
        print(create(books, month, args.output))


if __name__ == "__main__":
    main()
