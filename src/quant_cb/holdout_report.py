"""Render the fixed v1 validation report in memory. No registry or filesystem writes."""

import json

import numpy as np
import pandas as pd

from .report import annual, drawdown, metrics
from .settlement_report import settlement_summary, settlements

PORTFOLIOS = ("A", "B2", "V-nocredit")
LEDGERS = ("trades", "orders", "cashflows", "holdings", "events")


def _day(value):
    return pd.Timestamp(value).date().isoformat() if pd.notna(value) else None


def _benchmark(market, cfg, days):
    # Development metrics use close-to-close returns, including the first session.
    before = market.sessions[market.sessions < days[0]]
    if before.empty:
        raise ValueError("B1 缺少首日前一交易日")
    anchor = before[-1]
    index = market.index[cfg.backtest.benchmark_index].reindex(days.insert(0, anchor))
    if not np.isfinite(index).all() or not index.gt(0).all():
        raise ValueError("B1 基期或窗口内的交易日缺少有效收盘点位")
    return index.iloc[1:] / index.iloc[0] * cfg.execution.capital_yuan, anchor


def _performance(nav, capital, anchor):
    if nav.empty or not np.isfinite(nav).all() or nav.lt(0).any():
        raise ValueError("报告缺少有效日末资产")
    previous = nav.shift(fill_value=capital)
    starts = previous.groupby(nav.index.year).first()
    returns = nav.groupby(nav.index.year).last() / starts - 1
    monthly = (
        nav.groupby(nav.index.to_period("M")).last()
        / previous.groupby(nav.index.to_period("M")).first()
        - 1
    )
    drops = drawdown(nav, capital)
    trough = drops.idxmin()
    high_water = max(capital, nav.loc[:trough].max())
    peaks = nav.loc[:trough][nav.loc[:trough].eq(high_water)]
    peak = anchor if peaks.empty else peaks.index[-1]
    recovered = nav[(nav.index > trough) & nav.ge(high_water)]
    loss = max(0.0, float(-drops.loc[trough]))
    return {
        "cagr": float(annual(nav, capital)),
        "final_nav": float(nav.iloc[-1]),
        "annual_returns": {str(k): float(v) for k, v in returns.items()},
        "max_drawdown": loss,
        "drawdown_peak": _day(peak) if loss else None,
        "drawdown_trough": _day(trough) if loss else None,
        "recovery": _day(recovered.index[0]) if loss and not recovered.empty else None,
        "worst_month": float(monthly.min()),
        "worst_month_period": str(monthly.idxmin()),
    }


def _trading_costs(result, market, execution):
    t = result.trades
    if t.empty:
        return {"commission": 0.0, "slippage_cost": 0.0, "total_cost": 0.0}
    key = pd.MultiIndex.from_frame(t[["day", "code"]])
    openings = market.panel.open.reindex(key).to_numpy(dtype=float)
    if not np.isfinite(openings).all() or (openings <= 0).any():
        raise ValueError("成交缺少对应交易日开盘价")
    if not t.side.isin(["buy", "sell"]).all():
        raise ValueError("未知的成交方向")
    sign = np.where(t.side.eq("buy"), 1.0, -1.0)
    prices = t.price.to_numpy(dtype=float)
    qty = t.lots.to_numpy(dtype=float) * execution.lot_bonds
    if not np.allclose(
        prices, openings * (1 + sign * execution.slippage), atol=1e-8, rtol=1e-12
    ):
        raise ValueError("模拟成交价与冻结的开盘滑点不符")
    if not np.allclose(t.amount, qty * prices) or (qty <= 0).any():
        raise ValueError("成交金额和数量不能勾稽")
    commission = float(t.fee.sum())
    rate = execution.commission_rate
    rates = t.code.str[-2:].map(rate) if isinstance(rate, dict) else rate
    if not np.allclose(
        t.fee,
        np.maximum(t.amount * rates, execution.min_commission_yuan),
        rtol=1e-9,
        atol=1e-9,
    ):
        raise ValueError("逐笔佣金与分市场费率或最低收费不符")
    slippage = float(np.sum(qty * (prices - openings) * sign))
    return {
        "commission": commission,
        "slippage_cost": slippage,
        "total_cost": commission + slippage,
    }


def _market_events(market, days, anchor):
    if getattr(market, "notices", None) is None:
        raise ValueError("留出报告缺少公告事件清单")
    notices = market.notices.copy()
    plan_rows = []
    for code, schedule in getattr(market, "restructuring", {}).items():
        for row in schedule.itertuples():
            plan_rows.append(
                {
                    "code": code,
                    "available_date": row.Index,
                    "ann_date": pd.Timestamp(row.ann_date),
                    "event_date": row.pay_date,
                    "category": "重整清偿",
                    "source": "restructuring",
                    "status": "公告清偿安排",
                }
            )
    if plan_rows:
        notices = pd.concat([notices, pd.DataFrame(plan_rows)], ignore_index=True)
    for column in ("ann_date", "available_date", "event_date"):
        notices[column] = pd.to_datetime(notices[column])
    notices["record_type"] = "公告"
    # A weekend disclosure before the first session is observable at the first close.
    selected = notices.available_date.between(
        anchor, days[-1], inclusive="right"
    ) | notices.event_date.between(days[0], days[-1])
    notices = notices.loc[selected]
    panel = market.panel
    within = panel.index.get_level_values("day").isin(days)
    flags = panel.loc[within & (panel.redemption | panel.terminal | panel.delist_today)]
    effective = []
    for plan in plan_rows:
        pay = pd.Timestamp(plan["event_date"])
        if (
            pd.notna(pay)
            and days[0] <= pay <= days[-1]
            and plan["available_date"] <= pay
        ):
            effective.append(
                {
                    **plan,
                    "observation_date": pay,
                    "record_type": "重整约定付款观察日",
                }
            )
    for row in flags.reset_index().itertuples():
        if row.terminal and row.terminal_kind in {
            "default",
            "delisting",
            "restructuring",
        }:
            category = {
                "default": "违约",
                "delisting": "摘牌",
                "restructuring": "重整清偿",
            }[row.terminal_kind]
        elif row.redemption:
            category = "到期" if row.call_status == "公告到期赎回" else "强赎"
        elif row.terminal and row.terminal_kind == "redemption":
            category = "赎回摘牌"
        else:
            category = "摘牌"
        effective.append(
            {
                "code": row.code,
                "ann_date": pd.NaT,
                "available_date": row.day,
                "event_date": row.day,
                "category": category,
                "source": "market.panel",
                "status": row.terminal_kind if row.terminal else row.call_status,
                "record_type": "结算或摘牌交易日",
            }
        )
    records = pd.DataFrame.from_records(
        [*notices.to_dict("records"), *effective],
        columns=[*notices.columns, "observation_date"],
    )
    records["observation_date"] = pd.to_datetime(records.observation_date).fillna(
        records.available_date
    )
    return records.sort_values(["observation_date", "code", "record_type"])


def _event_treatment(notices, days, results, settlement_ledgers):
    rows = []
    for portfolio, r in results.items():
        positions = (
            r.holdings.pivot(index="day", columns="code", values="lots")
            .reindex(days)
            .fillna(0)
        )
        no_position = pd.Series(0.0, index=days)
        sales = {c: g for c, g in r.trades[r.trades.side.eq("sell")].groupby("code")}
        ledger = settlement_ledgers[portfolio]
        settlements = {c: g for c, g in ledger.groupby("code")}
        orders = {c: g for c, g in r.orders[r.orders.target.eq(0)].groupby("code")}
        for event in notices.itertuples():
            code = event.code
            observation = (
                days[max(0, days.searchsorted(event.observation_date))]
                if event.observation_date <= days[-1]
                else None
            )
            if observation is None:
                continue
            lots = positions.get(code, no_position)
            i = days.get_loc(observation)
            carried = 0.0 if i == 0 else float(lots.iloc[i - 1])
            held = float(lots.iloc[i])
            next_flat = lots.iloc[i:][lots.iloc[i:].eq(0)]
            endpoint = next_flat.index[0] if len(next_flat) else days[-1]
            sale = sales.get(code, r.trades.iloc[:0])
            sale = sale[sale.day.between(observation, endpoint)]
            flow = settlements.get(code, ledger.iloc[:0])
            flow = flow[flow.day.between(observation, endpoint)]
            orders_seen = orders.get(code, r.orders.iloc[:0])
            orders_seen = orders_seen[orders_seen.day.between(observation, endpoint)]
            last_sold = sales.get(code, r.trades.iloc[:0])
            prior_sales = last_sold.loc[last_sold.day < observation, "day"]
            outcome = "窗口结束时仍持仓"
            if len(flow):
                outcome = flow.treatment.iloc[0]
            elif not sale.empty and not next_flat.empty:
                outcome = (
                    "观察日开盘已卖出" if endpoint == observation else "此后卖出清仓"
                )
            elif not held and not carried:
                outcome = (
                    "此前已退出" if lots.iloc[:i].gt(0).any() else "截至观察日未持仓"
                )
            elif not next_flat.empty:
                raise ValueError(f"{code} 持仓清零未找到卖出或结算")
            rows.append(
                {
                    "portfolio": portfolio,
                    "code": code,
                    "record_type": event.record_type,
                    "category": event.category,
                    "source": event.source,
                    "status": event.status,
                    "ann_date": _day(event.ann_date),
                    "available_date": _day(event.available_date),
                    "event_date": _day(event.event_date),
                    "observation_day": _day(observation),
                    "prior_close_lots": carried,
                    "close_lots": held,
                    "treatment": outcome,
                    "prior_sale": _day(prior_sales.max()),
                    "exit_signal": _day(
                        orders_seen.signal.min()
                        if len(orders_seen)
                        else sale.signal.min()
                    ),
                    "sale_day": _day(sale.day.max()),
                    "sale_lots": float(sale.lots.sum()),
                    "sale_reason": ";".join(sale.reason.dropna().unique()),
                    "settlement_day": _day(flow.day.min()),
                    "settlement_kind": ",".join(flow.kind.unique()),
                    "cash_received": float(flow.amount.sum()),
                    "settlement_diagnosis": ";".join(flow.diagnosis),
                }
            )
    columns = [
        "portfolio",
        "code",
        "record_type",
        "category",
        "source",
        "status",
        "ann_date",
        "available_date",
        "event_date",
        "observation_day",
        "prior_close_lots",
        "close_lots",
        "treatment",
        "prior_sale",
        "exit_signal",
        "sale_day",
        "sale_lots",
        "sale_reason",
        "settlement_day",
        "settlement_kind",
        "cash_received",
        "settlement_diagnosis",
    ]
    return pd.DataFrame(rows, columns=columns)


def _verdicts(m, criteria):
    a, b1, b2, no_credit = (m[k] for k in ("A", "B1", "B2", "V-nocredit"))

    def rule(value, threshold, passed):
        return {"value": value, "threshold": threshold, "passed": bool(passed)}

    share = a["top5_profit_share"]
    b1_excess = a["cagr"] - b1["cagr"]
    limits = {
        "L1": rule(a["cagr"], criteria["min_cagr"], a["cagr"] >= criteria["min_cagr"]),
        "L2": rule(
            a["max_drawdown"],
            criteria["max_drawdown"],
            a["max_drawdown"] <= criteria["max_drawdown"],
        ),
        "L3": rule(
            b1_excess,
            criteria["min_excess_vs_b1"],
            b1_excess >= criteria["min_excess_vs_b1"],
        ),
        "L4": rule(
            share,
            criteria["max_top5_profit_share"],
            share is not None and share <= criteria["max_top5_profit_share"],
        ),
        "L5": rule(
            a["redemption_failures"],
            criteria["max_held_into_redemption"],
            a["redemption_failures"] <= criteria["max_held_into_redemption"],
        ),
    }
    excess = a["cagr"] - b2["cagr"]
    h1 = {"supported": bool(excess > 0), "cagr_excess_vs_b2": excess}
    dd_gap = no_credit["max_drawdown"] - a["max_drawdown"]
    month_gap = no_credit["worst_month"] - a["worst_month"]
    h3 = {
        "supported": bool(dd_gap > 0 and month_gap < 0),
        "nocredit_minus_a_drawdown": dd_gap,
        "nocredit_minus_a_worst_month": month_gap,
        "nocredit_minus_a_cagr": no_credit["cagr"] - a["cagr"],
    }
    return limits, {"H1": h1, "H3": h3}


def render_holdout_report(market, cfg, results, *, registration) -> dict[str, bytes]:
    """Build every report byte before the caller publishes the directory."""
    if set(results) != set(PORTFOLIOS):
        raise ValueError("需要 A、B2 和 V-nocredit 三份独立账本")
    days = market.sessions[
        market.sessions.to_series()
        .between(
            pd.Timestamp(cfg.backtest.holdout_start),
            pd.Timestamp(cfg.backtest.holdout_end),
        )
        .to_numpy()
    ]
    if not len(days) or not days.is_monotonic_increasing or not days.is_unique:
        raise ValueError("验证期交易日历有误")
    benchmark, anchor = _benchmark(market, cfg, days)
    capital = cfg.execution.capital_yuan
    m = {"B1": _performance(benchmark, capital, anchor)}
    daily_nav = pd.DataFrame({"B1": benchmark}, index=days)
    files = {}
    settlement_ledgers = {}
    for label in PORTFOLIOS:
        r = results[label]
        n = r.nav.set_index("day")
        if not n.index.equals(days):
            raise ValueError(f"{label} 净值未逐日覆盖验证区间")
        held = r.holdings.groupby("day").value.sum().reindex(days, fill_value=0)
        if not np.allclose(held + n.cash, n.nav, rtol=1e-10, atol=1e-7):
            raise ValueError(f"{label} 逐日持仓市值与现金不能勾稽")
        pure = metrics(r, market, cfg)
        ledger = settlements(r, market, cfg.execution)
        settlement_ledgers[label] = ledger
        outcomes = ledger[ledger.kind.eq("redemption_failure")]
        if len(outcomes) != pure["redemption_failures"]:
            raise ValueError("赎回结算现金流与事件计数不符")
        performance = _performance(n.nav, capital, anchor)
        if not np.isclose(m["B1"]["cagr"], pure["b1_cagr"]) or not np.isclose(
            performance["cagr"], pure["cagr"]
        ):
            raise ValueError("年化收益与开发期算法不一致")
        m[label] = {
            **performance,
            **_trading_costs(
                r,
                market,
                cfg.for_mode("real", "B2" if label == "B2" else "v1").execution,
            ),
            "annual_cash": {
                str(y): float(s)
                for y, s in (n.cash / n.nav).groupby(days.year).mean().items()
            },
            "top5_profit_share": pure["top5_profit_share"],
            "redemption_failures": len(outcomes),
            "settlements": settlement_summary(ledger),
        }
        daily_nav[label] = n.nav
        for ledger in LEDGERS + ("nav",):
            files[f"{label}/{ledger}.csv"] = (
                getattr(r, ledger).to_csv(index=False).encode("utf-8-sig")
            )
    events = _event_treatment(
        _market_events(market, days, anchor), days, results, settlement_ledgers
    )
    for label, flows in settlement_ledgers.items():
        logged = events.loc[
            events.portfolio.eq(label) & events.settlement_day.notna(),
            ["code", "settlement_day"],
        ]
        if not set(zip(flows.code, flows.day.map(_day))) <= set(
            logged.itertuples(index=False, name=None)
        ):
            raise ValueError(f"{label} 存在没有对应事件记录的结算")
    limits, hypotheses = _verdicts(m, cfg.holdout_criteria)
    summary = {
        "period": [_day(days[0]), _day(days[-1])],
        "benchmark_base_day": _day(anchor),
        "sessions": len(days),
        "config_hash": cfg.digest(),
        "data_hash": market.snapshot,
        "registration": registration,
        "metrics": m,
        "criteria": limits,
        "passed": all(t["passed"] for t in limits.values()),
        "hypotheses": hypotheses,
    }
    files["nav.csv"] = (
        daily_nav[["A", "B1", "B2", "V-nocredit"]]
        .to_csv(index_label="day")
        .encode("utf-8-sig")
    )
    files["events.csv"] = events.to_csv(index=False).encode("utf-8-sig")
    detail_cols = list(settlement_ledgers["A"].columns)
    summary_cols = list(m["A"]["settlements"])
    rows = []
    for k, g in settlement_ledgers.items():
        rows.extend(g.assign(portfolio=k, record_type="结算明细").to_dict("records"))
        totals = m[k]["settlements"]
        rows.append(
            {
                "portfolio": k,
                "record_type": "组合合计",
                **{c: totals[c] for c in summary_cols},
            }
        )
    combined = pd.DataFrame(
        rows, columns=["portfolio", "record_type", *detail_cols, *summary_cols]
    )
    files["settlements.csv"] = combined.to_csv(index=False).encode("utf-8-sig")
    files["summary.json"] = (
        json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    ).encode("utf-8")
    files["report.md"] = _markdown(summary, events).encode("utf-8")
    return files


def _markdown(summary, events):
    m, limits, h = summary["metrics"], summary["criteria"], summary["hypotheses"]

    def percent(x):
        return "无盈利券" if x is None else f"{x:.2%}"

    def points(x):
        return f"{x * 100:+.2f} 个百分点"

    verdict = "全部通过" if summary["passed"] else "未全部通过"
    labels = ("A", "B1", "B2", "V-nocredit")
    lines = [
        "# v1 留出期验证报告",
        "",
        f"{summary['period'][0]} 至 {summary['period'][1]}，共 {summary['sessions']} 个交易日。候选 A 的 L1–L5 {verdict}。",
        "",
        "| 门槛 | 实测 | 预注册条件 | 结果 |",
        "|---|---:|---|---|",
    ]
    definitions = {
        "L1": ("年化收益", "≥"),
        "L2": ("最大回撤", "≤"),
        "L3": ("相对 B1 年化超额", "≥"),
        "L4": ("前五只盈利券占全部盈利的比例", "≤"),
        "L5": ("持有至强赎或到期结算", "≤"),
    }
    for key, (name, op) in definitions.items():
        row = limits[key]
        display = (
            (lambda x: f"{x} 次")
            if key == "L5"
            else (points if key == "L3" else percent)
        )
        lines.append(
            f"| {key} {name} | {display(row['value'])} | {op} {display(row['threshold'])} | {'通过' if row['passed'] else '未通过'} |"
        )
    lines += [
        "",
        "## 假设检验",
        "",
        f"- **H1 {'获支持' if h['H1']['supported'] else '未获支持'}**。A 相对 B2 年化超额 {points(h['H1']['cagr_excess_vs_b2'])}，须严格大于零。",
        f"- **H3 {'获支持' if h['H3']['supported'] else '未获支持'}**。去信用过滤组合相对 A 的最大回撤幅度差为 {points(h['H3']['nocredit_minus_a_drawdown'])}，最差月收益差为 {points(h['H3']['nocredit_minus_a_worst_month'])}。两项分别须严格大于零、严格小于零。同期年化收益差为 {points(h['H3']['nocredit_minus_a_cagr'])}。",
        "",
        "## 同期表现",
        "",
        "| 组合 | 年化收益 | 最大回撤 | 前高日 | 谷底日 | 首次收复日 | 最差月份 | 月收益 |",
        "|---|---:|---:|---|---|---|---|---:|",
    ]
    for k in labels:
        r = m[k]
        recovered = r["recovery"] or ("期末尚未收复" if r["max_drawdown"] else "—")
        lines.append(
            f"| {k} | {r['cagr']:.2%} | {r['max_drawdown']:.2%} | {r['drawdown_peak'] or '—'} | {r['drawdown_trough'] or '—'} | {recovered} | {r['worst_month_period']} | {r['worst_month']:.2%} |"
        )
    lines += [
        "",
        f"B1 使用中证转债指数，以 {summary['benchmark_base_day']} 收盘为比较基点。首个验证交易日的收盘到收盘收益计入。各组年化均按 252 个交易日折算。B2 在合格池内可分割等权，扣单边滑点和对应交易所比例佣金，单笔最低佣金为零。",
        "",
        "## 年度收益与现金占比",
        "",
        "| 年份 | A 收益 | B1 收益 | B2 收益 | V-nocredit 收益 | A 平均现金占比 | B2 平均现金占比 | V-nocredit 平均现金占比 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for year in m["A"]["annual_returns"]:
        vals = [m[k]["annual_returns"][year] for k in labels] + [
            m[k]["annual_cash"][year] for k in PORTFOLIOS
        ]
        lines.append(f"| {year} | " + " | ".join(percent(v) for v in vals) + " |")
    lines += [
        "",
        "跨年收益接续上年末净值。现金占比为各交易日收盘现金除以当日总资产的算术平均。",
        "",
        "## 交易成本",
        "",
        "| 组合 | 佣金（元） | 滑点（元） | 合计（元） |",
        "|---|---:|---:|---:|",
    ]
    for k in PORTFOLIOS:
        r = m[k]
        lines.append(
            f"| {k} | {r['commission']:,.2f} | {r['slippage_cost']:,.2f} | {r['total_cost']:,.2f} |"
        )
    lines += [
        "",
        "佣金取实际逐笔扣款，滑点按实际成交张数乘成交价与未复权开盘价的方向差额求和。两项均已计入组合净值。",
        "",
        "## 强赎、到期、违约与重整清偿",
        "",
        "| 组合 | 持有至强赎或到期 | 已公告违约并按模型回收 | 其他摘牌或终止按模型回收 | 赎回仅估日期 | 赎回仅估税后金额 | 赎回日期与金额均估 | 赎回估算总笔数 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for k in PORTFOLIOS:
        s = m[k]["settlements"]
        lines.append(
            f"| {k} | {m[k]['redemption_failures']} | {s['disclosed_default']} | {s['other_model_recovery']} | {s['estimated_date_only']} | {s['estimated_price_only']} | {s['estimated_both']} | {s['estimated_total']} |"
        )
    lines += [
        "",
        "赎回估算按组合实际持有至赎回或到期的结算逐笔计数。公告缺税后金额时，模型采用面值加应计利息，并对利息扣税 20%。没有违约公告的摘牌回收仅代表模型假设。",
        "",
        "| 组合 | 已核实净额笔数 | 已核实净额（元） | 税后净额估算总笔数 | 估算入账合计（元） | 常规赎回估算笔数 / 元 | 重整估算笔数 / 元 | 其中中装小额档笔数 / 元 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for k in PORTFOLIOS:
        s = m[k]["settlements"]
        lines.append(
            f"| {k} | {s['verified_net_count']} | {s['verified_net_yuan']:,.2f} | {s['estimated_net_count']} | {s['estimated_net_yuan']:,.2f} | {s['redemption_estimated_count']} / {s['redemption_estimated_yuan']:,.2f} | {s['restructuring_estimated_count']} / {s['restructuring_estimated_yuan']:,.2f} | {s['zhongzhuang_estimated_count']} / {s['zhongzhuang_estimated_yuan']:,.2f} |"
        )
    lines += [
        "",
        "仅在实际持有至终止现金结算且缺少个人税后到账额时，才按每张本金加利息扣税 20% 后的余额估算。中装小额现金档每张本金 100 元、利息 0.63 元，对应税后估值 100.504 元。已核实净额与归属日期分别判断。逐笔本金、利息、各自来源、持有张数、日期或净额估算标识及各组合合计见[结算诊断明细](settlements.csv)。重整清偿不计入 L5。",
        "",
        f"事件清单含 {len(events)} 条组合处理记录，覆盖已归档公告、实际结算或摘牌交易日。每条公告按可用日映射到交易日，记录前一交易日收盘持仓、当天收盘持仓和随后第一次清仓的实际处置。日期早于窗口的已知公告，如事件日在窗口内，以首个交易日观察。多份公告可对应同一笔处置，L5 只按实际赎回结算现金流计次。[逐条事件和持仓处置](events.csv)",
        "",
        "| 处理结果 | A | B2 | V-nocredit |",
        "|---|---:|---:|---:|",
    ]
    for reason, grp in events.groupby("treatment"):
        counts = grp.portfolio.value_counts()
        lines.append(
            f"| {reason} | "
            + " | ".join(str(counts.get(k, 0)) for k in PORTFOLIOS)
            + " |"
        )
    lines += [
        "",
        "[逐日资产净值](nav.csv) · [机器可读结果与冻结登记](summary.json)",
        "",
    ]
    for k in PORTFOLIOS:
        lines.append(
            f"- {k} [逐笔成交]({k}/trades.csv) · [持仓]({k}/holdings.csv) · [订单]({k}/orders.csv) · [事件及估算诊断]({k}/events.csv) · [现金流]({k}/cashflows.csv)"
        )
    lines += [
        "",
        f"配置 SHA-256 `{summary['config_hash']}`  ",
        f"数据快照 SHA-256 `{summary['data_hash']}`  ",
        f"冻结代码提交 `{summary['registration']['code_commit']}`  ",
        f"签署记录提交 `{summary['registration']['record_commit']}`",
        "",
        "设计过滤条件时已知 2024 年 6 月的转债踩踏，留出期结果可能偏乐观。",
    ]
    return "\n".join(lines) + "\n"
