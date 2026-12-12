"""Monthly observations and the two calendar-based decisions on sealed daily books."""

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

from quant_cb.config import load
from quant_cb.engine import executable
from quant_cb.strategy import event_reasons, fee
from scripts.forward_rules import account_config

from .reconciliation import benchmark_points, reconcile_opening, valid_holdings
from .feed import file_hash


def account_parts(name):
    kind, amount = name.rsplit("-", 1)
    return kind, int(amount.removesuffix("k")) * 1000


def first_due(close_dates, first, months):
    anniversary = pd.Timestamp(first) + pd.DateOffset(months=months)
    return next((d for d in close_dates if pd.Timestamp(d) >= anniversary), None)


def verdicts(metrics, ic, months):
    early = months == 6
    valid = ic[(ic.signal == "price_score") & (ic.horizon == 1)].rank_ic.dropna()
    ic_ok = len(valid) > 0 and valid.mean() >= 0.02 and valid.gt(0).mean() >= 0.55
    results = {}
    for name, r in metrics.iterrows():
        kind, capital = account_parts(name)
        if kind in {"B1", "B2"} or (early and name not in {"C1-20k", "C1-W-20k"}):
            continue
        checks = {
            "执行核验": bool(r.execution_ok),
            "安全停止未触发": not bool(r.stopped),
            "相对B1年化超额": r.excess_b1 >= (0.03 if early else 0.02),
            "最大回撤": r.max_drawdown <= (0.15 if early else 0.25),
        }
        if kind != "C2":
            checks["同频随机收益百分位"] = r.return_percentile >= (70 if early else 60)
        if early:
            checks["每周价格IC"] = ic_ok
        if kind == "C3":
            checks["同本金C1年化对照"] = (
                r.cagr >= metrics.at[f"C1-{capital // 1000}k", "cagr"]
            )
        results[name] = {str(k): bool(v) for k, v in checks.items()}
    passed = {name for name, v in results.items() if all(v.values())}
    selected = []
    for kind in ("C1", "C2", "C3"):
        for capital in (20, 40):
            monthly = f"{kind}-{capital}k"
            weekly = f"C1-W-{capital}k"
            if monthly in passed:
                choice = monthly
                if (
                    not early
                    and kind == "C1"
                    and weekly in passed
                    and (
                        metrics.at[weekly, "cagr"] - metrics.at[monthly, "cagr"] >= 0.02
                        and metrics.at[weekly, "max_drawdown"]
                        <= metrics.at[monthly, "max_drawdown"]
                    )
                ):
                    choice = weekly
                selected.append(choice)
            elif kind == "C1" and weekly in passed:
                selected.append(weekly)
        if selected:
            break
    return {
        "months": months,
        "checks": results,
        "passed": sorted(passed),
        "selected": selected,
    }


def inspect_day(folder, previous, previous_orders, previous_holdings, state):
    """Check cash, marked holdings, opening executions and pending risk exits independently."""
    meta = json.loads((folder / "meta.json").read_text(encoding="utf8"))
    if "hashes" in meta and meta["hashes"] != {
        f.name: file_hash(f) for f in folder.iterdir() if f.name != "meta.json"
    }:
        raise ValueError(f"{folder.name} 账本文件摘要不符")
    ac = pd.read_csv(folder / "accounts.csv").set_index("account")
    holdings = pd.read_csv(folder / "holdings.csv")
    trades = pd.read_csv(folder / "trades.csv")
    orders = pd.read_csv(folder / "orders.csv")
    flows = pd.read_csv(folder / "cashflows.csv")
    events = pd.read_csv(folder / "events.csv")
    session = pd.Timestamp(folder.name)
    panel = pd.read_parquet(state / "forward-pit" / (folder.name + ".parquet")).xs(
        session, level="day"
    )
    cfg = load()
    output = []
    if not ac.index.is_unique or (
        previous is not None and set(ac.index) != set(previous.index)
    ):
        raise ValueError("当日账户集合不完整或重复")
    if (
        not ac.day.eq(folder.name).all()
        or not np.isfinite(ac[["cash", "nav", "cash_share"]]).all().all()
    ):
        raise ValueError("日账日期或金额无效")
    for table in (trades, orders, holdings, flows, events):
        if (
            not table.account.isin(ac.index).all()
            or not table.day.eq(folder.name).all()
        ):
            raise ValueError("流水账户或日期与日账不符")
    index_change, quote_gap, yesterday = benchmark_points(
        state, meta["first"], folder.name, cfg.backtest.benchmark_index
    )
    if (previous is None) != (meta["first"] == folder.name) or (
        previous is not None and not previous.day.eq(yesterday).all()
    ):
        raise ValueError("日账起点或前交易日错误")
    prior = (
        None
        if previous is None
        else pd.read_parquet(state / "forward-pit" / (yesterday + ".parquet")).xs(
            pd.Timestamp(yesterday), level="day"
        )
    )
    cal = pd.read_parquet(
        state / "forward-inputs" / folder.name / "announced_calendar.parquet"
    )
    dates = cal.cal_date.astype(str)
    following = dates[
        cal.is_open.astype(str).eq("1") & dates.gt(session.strftime("%Y%m%d"))
    ]
    if following.empty:
        raise ValueError("无法核对下次开盘")
    recorded = pd.Timestamp(meta["recorded_at"]).tz_convert("Asia/Shanghai")
    timely = recorded < pd.Timestamp(
        following.min(), tz="Asia/Shanghai"
    ) + pd.Timedelta(hours=9, minutes=30)
    timely = bool(
        timely
        and meta["feed_asof"] == folder.name
        and (not meta["week_end"] or (folder / "weekly_snapshot.csv").is_file())
    )
    for name, r in ac.iterrows():
        kind, capital = account_parts(name)
        if kind == "B1":
            output.append(
                {
                    "day": folder.name,
                    "account": name,
                    "ledger": bool(
                        np.isclose(r.nav, capital * index_change, rtol=1e-8)
                        and r.cash == r["count"] == r.cash_share == 0
                    ),
                    "index_pre_close_gap": quote_gap,
                    "fills": not any(
                        x.account.eq(name).any()
                        for x in (trades, orders, holdings, flows)
                    ),
                    "risk": True,
                    "timely": timely,
                    "recovered": meta["recovered"],
                    "estimated_settlements": 0,
                }
            )
            continue
        account_cfg = account_config(cfg, kind, capital)
        h = holdings[holdings.account.eq(name)]
        t = trades[trades.account.eq(name)]
        o = orders[orders.account.eq(name)]
        past = (
            previous_holdings[previous_holdings.account.eq(name)].set_index("code")
            if previous_holdings is not None
            else h.iloc[:0].set_index("code")
        )
        account_flows = flows[flows.account.eq(name)]
        cash = capital if previous is None else previous.at[name, "cash"]
        cash += account_flows.amount.sum()
        cash += t.amount.where(t.side.eq("sell"), -t.amount).sum() - t.fee.sum()
        ledger = (
            abs(cash - r.cash) < 1e-5
            and r.cash >= -1e-6
            and np.isclose(r.cash_share * r.nav, r.cash, atol=1e-6, rtol=1e-10)
            and abs(r.nav - r.cash - h.value.sum()) < 1e-5
            and len(h) == r["count"]
            and (
                h.empty
                or np.allclose(
                    h.lots * cfg.execution.lot_bonds * h.mark,
                    h.value,
                    atol=1e-6,
                    rtol=1e-10,
                )
            )
        )
        qty = past.lots.to_dict()
        fills = True
        for tr in t.itertuples():
            row = SimpleNamespace(**panel.loc[tr.code].to_dict())
            buy = tr.side == "buy"
            qty[tr.code] = qty.get(tr.code, 0) + (tr.lots if buy else -tr.lots)
            matches = (
                previous_orders[
                    (previous_orders.account == name)
                    & (previous_orders.code == tr.code)
                    & (previous_orders.signal == tr.signal)
                ]
                if previous_orders is not None
                else []
            )
            fills &= bool(
                len(matches)
                and pd.Timestamp(tr.signal) < session
                and executable(row, buy, account_cfg)
                and tr.side in {"buy", "sell"}
                and tr.lots > 0
                and np.isclose(
                    tr.price,
                    row.open * (1 + cfg.execution.slippage * (1 if buy else -1)),
                    atol=1e-8,
                    rtol=1e-10,
                )
                and np.isclose(
                    tr.amount,
                    tr.lots * cfg.execution.lot_bonds * tr.price,
                    atol=1e-6,
                    rtol=1e-10,
                )
                and np.isclose(
                    tr.slippage,
                    tr.lots * cfg.execution.lot_bonds * abs(tr.price - row.open),
                    atol=1e-8,
                    rtol=1e-10,
                )
                and np.isclose(
                    tr.fee, fee(tr.amount, account_cfg, tr.code), atol=1e-8, rtol=1e-10
                )
            )
        settled = set(account_flows.loc[account_flows.kind.ne("coupon"), "code"])
        instructions = (
            previous_orders.loc[previous_orders.account.eq(name)]
            if previous_orders is not None
            else o.iloc[:0]
        )
        errors, outcomes = reconcile_opening(
            name,
            cfg,
            capital,
            kind,
            capital if previous is None else previous.at[name, "cash"],
            past,
            instructions,
            t,
            o,
            events.loc[events.account.eq(name)],
            panel,
            prior,
            session,
            meta,
            settled,
        )
        if kind != "B2" and not valid_holdings(h, panel, account_cfg):
            errors.append("position_limits")
        fills &= not errors
        qty = {c: q for c, q in qty.items() if c not in settled and abs(q) > 1e-8}
        ledger &= set(h.code) == set(qty) and not h.code.duplicated().any()
        for holding in h.itertuples():
            bar = panel.loc[holding.code]
            expected = (
                bar.close
                if bar.vol > 0 and bar.close > 0
                else past.mark.get(holding.code, np.nan)
            )
            ledger &= np.isclose(
                holding.mark, expected, atol=1e-8, rtol=1e-10
            ) and np.isclose(
                holding.lots, qty.get(holding.code, np.nan), atol=1e-8, rtol=1e-10
            )
        risk = True
        if previous_orders is not None:
            overdue = previous_orders[
                previous_orders.account.eq(name)
                & previous_orders.target.eq(0)
                & previous_orders.reason.astype(str).str.startswith("E")
            ]
            for order in overdue.itertuples():
                if order.code in past.index and order.code in panel.index:
                    row = SimpleNamespace(**panel.loc[order.code].to_dict())
                    if executable(row, False, account_cfg):
                        sold = t.loc[
                            t.code.eq(order.code) & t.side.eq("sell"), "lots"
                        ].sum()
                        risk &= np.isclose(sold, past.at[order.code, "lots"])
        for code in h.code:
            reason = event_reasons(SimpleNamespace(**panel.loc[code].to_dict()), cfg)
            if reason:
                risk &= bool(
                    (
                        (o.code == code)
                        & (o.target == 0)
                        & o.reason.str.startswith("E")
                    ).any()
                )
        output.append(
            {
                "day": folder.name,
                "account": name,
                "ledger": bool(ledger),
                "fills": bool(fills),
                "order_errors": ",".join(errors),
                "order_outcomes": json.dumps(outcomes, sort_keys=True),
                "risk": risk,
                "timely": timely,
                "recovered": meta["recovered"],
                "estimated_settlements": int(
                    flows.loc[flows.account.eq(name), "amount_estimated"].eq(True).sum()
                ),
            }
        )
    return ac, orders, holdings, output


def render_month(state, first, through, output):
    state, output = Path(state), Path(output)
    folders = [
        p
        for p in sorted((state / "forward-v1/days").iterdir())
        if str(first) <= p.name <= str(through)
    ]
    if not folders or folders[0].name != str(first) or folders[-1].name != str(through):
        raise ValueError("前向月份缺少首尾账本")
    prev = prev_orders = prev_holdings = None
    navs, trades, checks, month_ends = [], [], [], []
    for p in folders:
        info = json.loads((p / "meta.json").read_text(encoding="utf8"))
        if info["first"] != str(first):
            raise ValueError("封存基准起点与登记首日不符")
        manifest = json.loads(
            (state / "forward-inputs" / p.name / "manifest.json").read_text(
                encoding="utf8"
            )
        )
        if prev is not None and manifest["previous"] != navs[-1].day.iloc[0]:
            raise ValueError("日账本不连续")
        prev, prev_orders, prev_holdings, check = inspect_day(
            p, prev, prev_orders, prev_holdings, state
        )
        checks.extend(check)
        navs.append(prev.reset_index())
        trades.append(pd.read_csv(p / "trades.csv"))
        if info["month_end"]:
            month_ends.append(p.name)
    if str(through) not in month_ends:
        raise ValueError("报告须截至月末交易日")
    nav = pd.concat(navs, ignore_index=True)
    trade = pd.concat(trades, ignore_index=True)
    audit = pd.DataFrame(checks)
    simulations = pd.read_csv(folders[-1] / "random.csv")
    ic = pd.read_csv(folders[-1] / "weekly_ic.csv")
    records = []
    for account, frame in nav.groupby("account"):
        kind, capital = account_parts(account)
        v = frame.set_index(pd.to_datetime(frame.day)).nav
        peak = v.cummax().clip(lower=capital)
        dd = (1 - v / peak).max()
        bymonth = v.groupby(v.index.to_period("M")).last()
        mret = bymonth / bymonth.shift(fill_value=capital) - 1
        tr = trade[trade.account == account]
        annual = (v.iloc[-1] / capital) ** (252 / len(v)) - 1
        peer = simulations[
            (simulations.capital == capital)
            & (simulations.frequency == ("weekly" if kind == "C1-W" else "monthly"))
        ]
        if (
            set(peer.seed) != set(range(1, 1001))
            or len(peer) != 1000
            or not np.isfinite(peer[["cagr", "max_drawdown"]]).all().all()
        ):
            raise ValueError("随机对照不完整")
        records.append(
            {
                "account": account,
                "nav": v.iloc[-1],
                "month_return": mret.iloc[-1],
                "total_return": v.iloc[-1] / capital - 1,
                "cagr": annual,
                "max_drawdown": dd,
                "worst_month": mret.min(),
                "annual_turnover": tr.amount.sum() / 2 / v.mean() * 252 / len(v),
                "commission": tr.fee.sum(),
                "slippage": tr.slippage.sum(),
                "mean_cash": frame.cash_share.mean(),
                "return_percentile": 100 * peer.cagr.le(annual).mean(),
                "drawdown_percentile": 100 * peer.max_drawdown.le(dd).mean(),
                "stopped": dd > 0.25,
                "execution_ok": bool(
                    audit.loc[
                        audit.account == account, ["ledger", "fills", "risk", "timely"]
                    ]
                    .all()
                    .all()
                ),
            }
        )
    metrics = pd.DataFrame(records).set_index("account")
    for name in metrics.index:
        _, capital = account_parts(name)
        for b in ("B1", "B2"):
            metrics.loc[name, "excess_" + b.lower()] = (
                metrics.at[name, "cagr"] - metrics.at[f"{b}-{capital // 1000}k", "cagr"]
            )
        metrics.loc[name, "execution_ok"] &= metrics.at[
            f"B1-{capital // 1000}k", "execution_ok"
        ]
    output.mkdir(parents=True, exist_ok=True)
    metrics.to_csv(output / "metrics.csv")
    nav.to_csv(output / "daily-nav.csv", index=False)
    audit.to_csv(output / "execution.csv", index=False)
    ic.to_csv(output / "weekly-ic.csv", index=False)
    flow = pd.concat(
        [pd.read_csv(p / "cashflows.csv") for p in folders], ignore_index=True
    )
    flow.to_csv(output / "cashflows.csv", index=False)
    settlements = [
        row
        for p in folders
        if (p / "settlements.json").exists()
        for row in json.loads((p / "settlements.json").read_text(encoding="utf8"))
    ]
    (output / "settlements.json").write_text(
        json.dumps(settlements, ensure_ascii=False, indent=2) + "\n", encoding="utf8"
    )
    quality = [
        row
        for p in folders
        if (p / "feature-quality.json").exists()
        for row in json.loads((p / "feature-quality.json").read_text(encoding="utf8"))
    ]
    (output / "feature-quality.json").write_text(
        json.dumps(quality, ensure_ascii=False, indent=2) + "\n", encoding="utf8"
    )
    q = simulations.groupby(["capital", "frequency"])[
        ["cagr", "max_drawdown"]
    ].quantile([0.05, 0.25, 0.5, 0.75, 0.95])
    q.to_csv(output / "random-quantiles.csv")
    decisions = [
        verdicts(metrics, ic, m)
        for m in (6, 12)
        if first_due(month_ends, first, m) == str(through)
    ]
    (output / "decisions.json").write_text(
        json.dumps(decisions, ensure_ascii=False, indent=2) + "\n", encoding="utf8"
    )
    lines = [
        f"# 前向模拟月报 · {str(through)[:7]}",
        "",
        f"首个信号日 {first}，截至 {through}，共 {len(folders)} 个交易日。",
        "",
        "| 组合 | 净值（元） | 本月 | 累计 | 年化 | 最大回撤 | 年化超额 B1 / B2 | 同频 R 收益 / 回撤百分位 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for a, r in metrics.iterrows():
        lines.append(
            f"| {a} | {r.nav:,.2f} | {r.month_return:.2%} | {r.total_return:.2%} | {r.cagr:.2%} | {r.max_drawdown:.2%} | {100 * r.excess_b1:+.2f} / {100 * r.excess_b2:+.2f} 点 | {r.return_percentile:.1f} / {r.drawdown_percentile:.1f} |"
        )
    lines.extend(["", "## 执行与判据", ""])
    breached = metrics.index[metrics.stopped].tolist()
    lines.append("累计触发 25% 安全停止的账户：" + ("、".join(breached) or "无") + "。")
    failed = metrics.index[~metrics.execution_ok].tolist()
    lines.append("累计执行核验异常账户：" + ("、".join(failed) or "无") + "。")
    lines.append(
        f"已记录现金流中使用估算到账金额 {int(audit.estimated_settlements.sum())} 笔。"
    )
    lines.append(
        f"[终止结算分项及估算依据](settlements.json) · [C3 特征质量](feature-quality.json)，"
        f"缺失率超过阈值的特征日共 {sum(bool(row['over_threshold']) for row in quality)} 项。"
    )
    for d in decisions:
        names = "、".join(d["selected"]) or "无"
        lines.append(
            f"{d['months']} 个月评估按登记优先级选出：{names}。逐条判定见 decisions.json。"
        )
        if d["months"] == 12:
            lines.append("提前启用的版本若未通过本次正式判据，须停止实盘。")
    if not decisions:
        lines.append("本月尚无到期的新判定。")
    lines.extend(
        [
            "",
            "[完整指标、成本与现金占比](metrics.csv) · [逐日净值](daily-nav.csv) · [执行检查](execution.csv) · [现金流与结算估算](cashflows.csv) · [判据](decisions.json)",
            "",
            "## 信号",
            "",
        ]
    )
    for (signal, horizon), group in ic.groupby(["signal", "horizon"]):
        v = group.rank_ic.dropna()
        if len(v):
            lines.append(
                f"- {signal} 第 {horizon} 周平均 IC {v.mean():+.4f}，正值 {v.gt(0).sum()}/{len(v)}。"
            )
    lines.extend(
        ["", "[每周 IC](weekly-ic.csv) · [同本金、同频率 R 分布](random-quantiles.csv)"]
    )
    (output / "report.md").write_text("\n".join(lines) + "\n", encoding="utf8")
