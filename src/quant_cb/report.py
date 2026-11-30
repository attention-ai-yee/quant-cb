import hashlib
import json
import math
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from uuid import uuid4

import numpy as np
import pandas as pd
import yaml
from matplotlib.figure import Figure

from .settlement_report import settlement_summary, settlements
from .sync import settings


def annual(nav, capital):
    return (nav.iloc[-1] / capital) ** (252 / len(nav)) - 1


def drawdown(nav, capital):
    peak = nav.cummax().clip(lower=capital)
    return nav / peak - 1


def metrics(result, market, cfg):
    n = result.nav.set_index("day")
    capital = cfg.execution.capital_yuan
    r = n.nav.pct_change()
    r.iloc[0] = n.nav.iloc[0] / capital - 1
    vol = r.std() * np.sqrt(252)
    start_nav = n.nav.shift(fill_value=capital)
    annual_by_year = {
        str(y): float(g.nav.iloc[-1] / start_nav.loc[g.index[0]] - 1)
        for y, g in n.groupby(n.index.year)
    }
    m = {
        "cagr": annual(n.nav, capital),
        "max_drawdown": max(0.0, -drawdown(n.nav, capital).min()),
        "volatility": vol,
        "sharpe": r.mean() * 252 / vol if vol > 0 else None,
        "sharpe_after_cash": (
            (r.mean() * 252 - cfg.stress["cash_rate"]) / vol if vol > 0 else None
        ),
        "annual_turnover": result.trades.amount.sum() / 2 / n.nav.mean() * 252 / len(n),
        "annual_returns": annual_by_year,
        "average_cash_share": n.cash_share.mean(),
        "worst_month": ((1 + r).groupby(r.index.to_period("M")).prod() - 1).min(),
        "total_commission": float(result.trades.fee.sum()),
        "trades": len(result.trades),
        "redemption_failures": int(
            (result.events.reason == "redemption_failure").sum()
        ),
        "trading_days": len(n),
        "final_nav": float(n.nav.iloc[-1]),
    }
    event_counts = (
        result.events.reason.str.split("|", regex=False).explode().value_counts()
    )
    m["risk_event_counts"] = {
        k: int(event_counts.get(k, 0)) for k in ("E1", "E2", "E3", "E4", "E5", "E6")
    }
    t = result.trades.copy()
    t["cash_delta"] = np.where(t.side == "buy", -t.amount, t.amount) - t.fee
    pnl = (
        t.groupby("code")
        .cash_delta.sum()
        .add(result.cashflows.groupby("code").amount.sum(), fill_value=0)
    )
    last = result.holdings[result.holdings.day == n.index[-1]].set_index("code").value
    pnl = pnl.add(last, fill_value=0).sort_values(ascending=False)
    winners = pnl[pnl > 0]
    m["top5_profit_share"] = (
        winners.head(5).sum() / winners.sum() if len(winners) else None
    )
    m["profit_by_bond"] = pnl.to_dict()
    for label, code in [
        ("b1", cfg.backtest.benchmark_index),
        ("equity", settings()["equity_index"]),
    ]:
        if code not in market.index:
            continue
        idx = market.index[code].sort_index()
        ir = idx.pct_change(fill_method=None).reindex(n.index)
        if ir.isna().any():
            continue
        bm = (1 + ir).cumprod()
        m[label + "_cagr"] = annual(bm, 1)
        m["beta_" + label] = r.cov(ir) / ir.var() if ir.var() > 0 else None
        if label == "b1":
            m["excess_vs_b1"] = m["cagr"] - m["b1_cagr"]
            weeks = r.index.to_period("W-FRI")
            w = (1 + r).groupby(weeks).prod() - (1 + ir).groupby(weeks).prod()
            m["weekly_excess_t"] = (
                w.mean() / w.std() * np.sqrt(len(w)) if w.std() > 0 else None
            )
    return {
        k: (
            (float(v) if math.isfinite(v) else None)
            if isinstance(v, (np.floating, float))
            else v
        )
        for k, v in m.items()
    }


def diagnostics(result, market, out, price_min):
    h = result.holdings.copy()
    exposure = []
    for day, grp in h[h.day.isin(result.pools.day.unique())].groupby("day"):
        total = grp.value.sum()

        def weighted(col, grp=grp):
            good = grp[col].notna()
            return (
                np.average(grp.loc[good, col], weights=grp.loc[good, "value"])
                if good.any()
                else np.nan
            )

        exposure.append(
            {
                "day": day,
                "mean_price": weighted("mark"),
                "mean_premium": weighted("premium"),
                "mean_years_left": weighted("years_left"),
                "held_value": total,
            }
        )
    pd.DataFrame(
        exposure,
        columns=["day", "mean_price", "mean_premium", "mean_years_left", "held_value"],
    ).to_csv(out / "weekly_exposure.csv", index=False)
    for col in ["industry", "rating", "years_left"]:
        weights = (
            h.groupby(["day", col], dropna=False)
            .agg(count=("code", "size"), value=("value", "sum"))
            .reset_index()
        )
        weights["weight"] = weights.value / weights.day.map(
            result.nav.set_index("day").nav
        )
        weights.to_csv(out / (col + "_exposure.csv"), index=False)
    px = market.panel.close.where(
        (market.panel.close > 0) & (market.panel.vol > 0)
    ).unstack("code")
    follow = []
    pool = result.pools.set_index(["day", "code"])
    for t in result.trades[result.trades.side == "sell"].itertuples():
        event = t.reason.startswith("E")
        key = (t.signal, t.code)
        floor = (
            "F3" in t.reason and key in pool.index and pool.at[key, "close"] < price_min
        )
        if not (event or floor):
            continue
        for horizon in [20] if event else [20, 60]:
            pos = px.index.get_loc(t.day) + horizon
            after = px.iloc[pos][t.code] if pos < len(px.index) else np.nan
            follow.append(
                {
                    "day": t.day,
                    "code": t.code,
                    "reason": t.reason,
                    "horizon": horizon,
                    "price_return": after / t.price - 1,
                }
            )
    pd.DataFrame(
        follow, columns=["day", "code", "reason", "horizon", "price_return"]
    ).to_csv(out / "exit_followup.csv", index=False)
    # Cross-sectional forward returns by outstanding balance, only for diagnostics.
    size = []
    dates = sorted(result.pools.day.unique())
    for d, g in result.pools[result.pools.eligible].groupby("day"):
        idx = dates.index(d)
        if idx + 1 == len(dates):
            continue
        left = market.sessions.searchsorted(d, side="right")
        right = market.sessions.searchsorted(dates[idx + 1], side="right")
        if right >= len(market.sessions):
            continue
        a = market.panel.xs(market.sessions[left])
        b = market.panel.xs(market.sessions[right])
        buckets = pd.qcut(g.remain_yi, 4, duplicates="drop")
        f = g.assign(
            group=buckets.astype(str),
            ret=g.code.map(b.open.where((b.open > 0) & (b.vol > 0)))
            / g.code.map(a.open.where((a.open > 0) & (a.vol > 0)))
            - 1,
        )
        for group, block in f.groupby("group"):
            size.append(
                {
                    "day": d,
                    "size_range": group,
                    "mean_open_return": block.ret.mean(),
                    "observations": block.ret.count(),
                    "eligible_count": len(block),
                }
            )
    pd.DataFrame(
        size,
        columns=[
            "day",
            "size_range",
            "mean_open_return",
            "observations",
            "eligible_count",
        ],
    ).to_csv(out / "size_groups.csv", index=False)


def write_report(out):
    n = pd.read_csv(out / "nav.csv", parse_dates=["day"]).set_index("day")
    m = json.loads((out / "metrics.json").read_text("utf8"))
    meta = json.loads((out / "meta.json").read_text("utf8"))
    capital = yaml.safe_load((out / "config.yaml").read_text("utf8"))["execution"][
        "capital_yuan"
    ]
    fig = Figure(figsize=(10, 7))
    axes = fig.subplots(3, 2)
    for ax, series, label in [
        (axes[0, 0], n.nav, "NAV (CNY)"),
        (axes[0, 1], drawdown(n.nav, capital), "Drawdown"),
        (axes[1, 0], n["count"], "Holdings"),
        (axes[1, 1], n.cash_share, "Cash weight"),
    ]:
        ax.plot(series.index, series.values)
        ax.set_title(label)
        ax.tick_params(axis="x", rotation=25, labelsize=8)
    axes[2, 0].bar(list(m["annual_returns"]), list(m["annual_returns"].values()))
    axes[2, 0].set_title("Calendar year returns")
    axes[2, 1].axis("off")
    fig.tight_layout()
    fig.savefig(out / "performance.png")
    lines = [
        "# 可转债开发期研究报告",
        "",
        f"数据来源 **{meta['source']}**。区间 {n.index[0].date()} 至 {n.index[-1].date()}。",
        "",
        f"候选 {meta['score']}，模式 {meta['mode']}，组合 {meta['style']}，变体 {meta['variant']}。",
        "",
        "| 指标 | 数值 |",
        "|---|---|",
    ]
    labels = {
        "final_nav": ("期末资产（元）", ",.2f"),
        "cagr": ("年化收益", ".2%"),
        "max_drawdown": ("最大回撤幅度", ".2%"),
        "volatility": ("年化波动率", ".2%"),
        "worst_month": ("最差月份", ".2%"),
        "sharpe": ("夏普比率", ".3f"),
        "sharpe_after_cash": ("扣除现金替代收益的夏普比率", ".3f"),
        "b1_cagr": ("中证转债指数年化收益", ".2%"),
        "excess_vs_b1": ("相对中证转债指数的年化超额", ".2%"),
        "beta_b1": ("对中证转债指数的 beta", ".3f"),
        "beta_equity": ("对中证全指的 beta", ".3f"),
        "weekly_excess_t": ("周超额收益 t 值", ".3f"),
        "top5_profit_share": ("前五只盈利券的盈利占比", ".2%"),
        "annual_turnover": ("年化单边换手率", ".2%"),
        "average_cash_share": ("平均现金占比", ".2%"),
        "trades": ("成交笔数", "d"),
        "total_commission": ("佣金合计（元）", ",.2f"),
        "redemption_failures": ("持有至赎回次数", "d"),
    }
    for k, (name, fmt) in labels.items():
        v = m.get(k)
        lines.append(
            f"| {name} | {format(v, fmt) if v is not None else '无有效观测'} |"
        )
    if "settlements" in m:
        s = m["settlements"]
        lines.extend(
            [
                "",
                "## 终止结算",
                "",
                "| 税后净额依据 | 笔数 | 入账金额（元） |",
                "|---|---:|---:|",
            ]
        )
        for label, key in [
            ("已核实个人税后净额", "verified_net"),
            ("税后净额估算合计", "estimated_net"),
            ("其中常规赎回或到期估算", "redemption_estimated"),
            ("其中重整现金估算", "restructuring_estimated"),
            ("重整估算中的中装小额档", "zhongzhuang_estimated"),
        ]:
            lines.append(f"| {label} | {s[key + '_count']} | {s[key + '_yuan']:,.2f} |")
        lines.extend(
            [
                "",
                f"仅估日期 {s['estimated_date_only']} 笔，赎回日期与金额均估 {s['estimated_both']} 笔。估算按实际持仓的每张本金加税后利息入账。每笔依据、张数、金额和退出诊断见[结算明细](settlements.csv)。",
            ]
        )
    if "rule_usage" in m:
        lines.extend(
            ["", "## v1 替代规则使用次数", "", "| 口径 | 次数 |", "|---|---:|"]
        )
        lines.extend(
            f"| {label} | {count} |" for label, count in m["rule_usage"].items()
        )
        if m.get("settlement_reviews"):
            lines.extend(["", "### 估算结算逐笔复核", ""] + m["settlement_reviews"])
    lines += [
        "",
        "![净值与风险](performance.png)",
        "",
        "## 风险暴露",
        "",
        "风险事件次数（按首次触发）："
        + "、".join(f"{k} {v}" for k, v in m.get("risk_event_counts", {}).items()),
        "",
        "[周度加权均价、溢价率和期限](weekly_exposure.csv) · [行业](industry_exposure.csv) · [评级](rating_exposure.csv) · [期限](years_left_exposure.csv)",
        "",
        "[事件与跌破价格下限后的收益](exit_followup.csv) · [按余额分组的开盘到开盘价格收益](size_groups.csv)",
        "",
        f"配置 SHA-256 `{meta['config_hash']}`  ",
        f"数据 SHA-256 `{meta['data_hash']}`  ",
        f"代码 `{meta['git']}`，源码 SHA-256 `{meta['source_hash']}`",
    ]
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf8")


def metadata(cfg, market, score, mode, style, variant):
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=False
    )
    code = hashlib.sha256()
    for f in sorted(Path(__file__).parent.glob("*.py")):
        code.update(f.name.encode() + f.read_bytes())
    return {
        "created": datetime.now(UTC).isoformat(),
        "source": market.source,
        "score": score,
        "mode": mode,
        "style": style,
        "costs": cfg.execution.model_dump(
            include={"commission_rate", "min_commission_yuan", "slippage"}
        ),
        "b2_definition": (
            "全合格池可分割等权，按交易所计比例佣金和滑点，最低佣金为零"
            if style == "B2"
            else None
        ),
        "variant": variant,
        "command": sys.argv,
        "config_hash": cfg.digest(),
        "data_config_hash": hashlib.sha256(
            Path("config/data.yaml").read_bytes()
        ).hexdigest(),
        "data_hash": market.snapshot,
        "git": proc.stdout.strip() or "uncommitted",
        "source_hash": code.hexdigest(),
        "packages": {
            k: version(k)
            for k in (
                "quant-cb",
                "pandas",
                "numpy",
                "duckdb",
                "pyarrow",
                "pydantic",
                "matplotlib",
            )
        },
    }


def save(result, market, cfg, score, mode, style, variant, root=Path("runs")):
    cfg = cfg.for_mode(mode, style)
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    run_id = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid4().hex[:10]
    out = root / ("." + run_id)
    out.mkdir()
    meta = metadata(cfg, market, score, mode, style, variant)
    (out / "config.yaml").write_text(
        yaml.safe_dump(
            cfg.model_dump(mode="json"), allow_unicode=True, sort_keys=False
        ),
        encoding="utf8",
    )
    (out / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf8"
    )
    for field, file in [
        ("nav", "nav"),
        ("holdings", "holdings"),
        ("orders", "orders"),
        ("trades", "trades"),
        ("events", "events"),
        ("cashflows", "cashflows"),
        ("pools", "universe"),
    ]:
        getattr(result, field).to_csv(out / (file + ".csv"), index=False)
    counts = []
    for d, g in result.pools.groupby("day"):
        reasons = g.reasons.str.split("|", regex=False).explode()
        counts.append(
            {
                "day": d,
                "eligible": g.eligible.sum(),
                **reasons[reasons != ""].value_counts().to_dict(),
            }
        )
    pd.DataFrame(counts).fillna(0).to_csv(out / "universe_stats.csv", index=False)
    m = metrics(result, market, cfg)
    ledger = settlements(result, market, cfg.execution)
    m["settlements"] = settlement_summary(ledger)
    ledger.to_csv(out / "settlements.csv", index=False, encoding="utf-8-sig")
    if market.rule_usage is not None:
        est = result.events[result.events.reason.str.startswith("估算结算", na=False)]
        m["rule_usage"] = {
            **market.rule_usage,
            "F11 单独阻止新买（调仓信号券次）": int(
                (result.pools.f11_new_only & result.pools.reasons.eq("F11")).sum()
            ),
            "估算结算日期（持仓次）": int(est.reason.str.contains("日期=1").sum()),
            "估算税后金额（持仓次）": m["settlements"]["estimated_net_count"],
        }
        m["settlement_reviews"] = [
            f"- {r.day.date()} {r.code} {r.reason}" for r in est.itertuples()
        ]
    (out / "metrics.json").write_text(
        json.dumps(m, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf8"
    )
    diagnostics(result, market, out, cfg.universe.price_min)
    write_report(out)
    out.rename(root / run_id)
    with sqlite3.connect(root / "registry.sqlite") as db:
        db.execute(
            "create table if not exists runs(id text primary key,meta text,metrics text,start text,end text)"
        )
        db.execute(
            "insert into runs values(?,?,?,?,?)",
            (
                run_id,
                json.dumps(meta, ensure_ascii=False),
                json.dumps(m),
                str(result.nav.day.min().date()),
                str(result.nav.day.max().date()),
            ),
        )
    return root / run_id, m
