import json
from pathlib import Path
from uuid import uuid4

from .engine import simulate
from .report import metrics, save
from .strategy import choose


def variant_config(cfg, variant):
    c = cfg.model_copy(deep=True)
    changes = {
        "S1": (c.strategy, "n_target", 10),
        "S2": (c.strategy, "n_target", 20),
        "S3": (c.universe, "price_max", 120),
        "S4": (c.universe, "price_max", 140),
        "S5": (c.universe, "price_min", 85),
        "S6": (c.universe, "price_min", 95),
        "S7": (c.strategy, "rebalance_freq", "biweekly"),
        "S8": (c.strategy, "k_exit", c.strategy.n_target),
        "S9": (c.strategy, "max_bonds_per_industry", c.strategy.n_target),
    }
    if variant in changes:
        group, k, v = changes[variant]
        setattr(group, k, v)
    elif variant == "stress":
        for k in ("slippage", "min_commission_yuan"):
            setattr(c.execution, k, c.stress[k])
    elif variant != "default":
        raise ValueError("变体仅支持 default 或 S1–S9 及成本压力测试")
    return c


def development(market, cfg, root, full=True, *, expected_decisions=None):
    cache = {}
    runs = {}

    def decision(name, value, measured):
        if expected_decisions is not None and value != expected_decisions[name]:
            raise ValueError(
                f"开发期 {name} 结论改变，停止。原登记 {expected_decisions[name]}，"
                f"本次 {value}，实测 {measured}。已保存运行 {runs.keys()}，目录 {root}"
            )
        return value

    def test(label, score, mode="real", style="v1", variant="default"):
        config = variant_config(cfg, variant)
        result = simulate(market, config, score, mode, style, cache)
        path, m = save(result, market, config, score, mode, style, variant, root)
        runs[label] = {
            "run": path.name,
            "cagr": m["cagr"],
            "max_drawdown": m["max_drawdown"],
            "annual_returns": m["annual_returns"],
            "top5_profit_share": m["top5_profit_share"],
        }
        return m

    a, b = test("A", "A"), test("B", "B")
    selected = choose(a["cagr"], a["max_drawdown"], b["cagr"], b["max_drawdown"], cfg)
    decision("D0", selected, {"A": a["cagr"], "B": b["cagr"]})
    base = {"A": a, "B": b}[selected]
    summary = {
        "source": market.source,
        "config_hash": cfg.digest(),
        "data_hash": market.snapshot,
        "selected": selected,
        "runs": runs,
    }
    if full:
        crit = cfg.dev_criteria
        tests = {}

        def check(name, value, passed):
            tests[name] = decision(name, bool(passed), value)

        check("D1", base["cagr"], base["cagr"] >= crit["min_cagr"])
        check("D2", base["max_drawdown"], base["max_drawdown"] <= crit["max_drawdown"])
        excess = base.get("excess_vs_b1", float("-inf"))
        check("D3", excess, excess >= crit["min_excess_vs_b1"])
        worst = min(base["annual_returns"].values())
        check("D7", worst, worst >= crit["worst_year_min_return"])
        b2 = test("B2", selected, style="B2")
        excess_b2 = base["cagr"] - b2["cagr"]
        check("D4", excess_b2, excess_b2 > crit["min_excess_vs_b2"])
        for style in ["price", "premium", "nocredit"]:
            test(style, selected, style=style)
        fr = test("frictionless", selected, "frictionless")
        a_free = fr if selected == "A" else test("A-frictionless", "A", "frictionless")
        b2_free = test("B2-frictionless", selected, "frictionless", "B2")
        zero = cfg.model_copy(deep=True)
        zero.execution.slippage = zero.execution.commission_rate = (
            zero.execution.min_commission_yuan
        ) = 0.0
        zero_metrics = metrics(
            simulate(market, zero, selected, pool_cache=cache), market, zero
        )
        stress = test("stress", selected, variant="stress")
        check("D5", stress["cagr"], stress["cagr"] >= crit["stress_min_cagr"])
        passed = 0
        for i in range(1, 10):
            m = test(f"S{i}", selected, variant=f"S{i}")
            passed += int(
                m["cagr"] >= crit["sensitivity_pass_cagr"]
                and m["max_drawdown"] <= crit["sensitivity_pass_max_drawdown"]
            )
        check("D6", passed, passed >= crit["sensitivity_min_pass"])
        summary.update(
            criteria=tests,
            passed=all(tests.values()),
            sensitivity_pass_count=passed,
            cost_drag=zero_metrics["cagr"] - base["cagr"],
            frictionless_gap=fr["cagr"] - base["cagr"],
            b1_cagr=base.get("b1_cagr"),
            excess_vs_b2=base["cagr"] - b2["cagr"],
            b2_trades=b2["trades"],
            b2_commission=b2["total_commission"],
            b2_final_nav=b2["final_nav"],
            a_excess_vs_b2=a["cagr"] - b2["cagr"],
            a_free_cagr=a_free["cagr"],
            b2_free_cagr=b2_free["cagr"],
            free_excess_vs_b2=a_free["cagr"] - b2_free["cagr"],
        )
    path = Path(root) / ("development-" + uuid4().hex[:12] + ".json")
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8")
    md = path.with_suffix(".md")
    lines = [
        "# 开发期比较",
        "",
        market.source,
        "",
        f"D0 选中 **{selected}**。",
        "",
        "| 组合 | 年化收益 | 最大回撤 | 报告 |",
        "|---|---:|---:|---|",
    ]
    for k, v in runs.items():
        lines.append(
            f"| {k} | {v['cagr']:.2%} | {v['max_drawdown']:.2%} | [报告]({v['run']}/report.md) |"
        )
    if base.get("rule_usage"):
        lines.extend(
            [
                "",
                f"## 候选 {selected} 的替代规则用量",
                "",
                "| 统计口径 | 次数 |",
                "|---|---:|",
            ]
        )
        lines.extend(
            f"| {name} | {count} |" for name, count in base["rule_usage"].items()
        )
    if full:
        lines += [
            "",
            "## 年度收益与风格对照",
            "",
            "| 年份 | A | B | B2 合格池等权 | B3 低价 | B3 低溢价 |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        for year in sorted(base["annual_returns"]):
            values = [
                runs[k]["annual_returns"][year]
                for k in ("A", "B", "B2", "price", "premium")
            ]
            lines.append(f"| {year} | " + " | ".join(f"{v:.2%}" for v in values) + " |")
        share = base["top5_profit_share"]
        concentration = format(share, ".2%") if share is not None else "无盈利券"
        lines += [
            "",
            f"候选 {selected} 盈利前五只券占全部盈利券利润的比例为 {concentration}。",
            "",
            f"实资 A 对 B2 的年化差为 {summary['a_excess_vs_b2'] * 100:+.2f} 个百分点。B2 使用两市比例佣金、同样滑点及零最低收费。",
            f"双方均可分割且零佣金、零滑点时，A 年化 {a_free['cagr']:.2%}，B2 年化 {b2_free['cagr']:.2%}，差 {summary['free_excess_vs_b2'] * 100:+.2f} 个百分点。",
        ]
        data = [
            ("D1", "年化收益", base["cagr"], "≥", crit["min_cagr"]),
            ("D2", "最大回撤", base["max_drawdown"], "≤", crit["max_drawdown"]),
            (
                "D3",
                "相对中证转债指数的年化超额",
                base.get("excess_vs_b1"),
                "≥",
                crit["min_excess_vs_b1"],
            ),
            (
                "D4",
                "相对合格池等权的年化超额",
                summary["excess_vs_b2"],
                ">",
                crit["min_excess_vs_b2"],
            ),
            (
                "D5",
                "成本压力下的年化收益",
                stress["cagr"],
                "≥",
                crit["stress_min_cagr"],
            ),
            ("D6", "通过的敏感性变体", passed, "≥", crit["sensitivity_min_pass"]),
            (
                "D7",
                "最差年度收益",
                min(base["annual_returns"].values()),
                "≥",
                crit["worst_year_min_return"],
            ),
        ]
        lines += [
            "",
            "## 开发期门槛",
            "",
            "| 检验 | 实测 | 门槛 | 结果 |",
            "|---|---:|---:|---|",
        ]
        for key, label, value, op, limit in data:
            fmt = ".0f" if key == "D6" else ".2%"
            measured = format(value, fmt) if value is not None else "缺少基准数据"
            lines.append(
                f"| {key} {label} | {measured} | {op} {format(limit, fmt)} | {'通过' if tests[key] else '未通过'} |"
            )
        lines += [
            "",
            f"整手组合的年化成本拖累为 {summary['cost_drag']:.2%}，可分割零成本组合与实资组合的年化差距为 {summary['frictionless_gap']:.2%}。",
            (
                f"B2 以同样的 {cfg.execution.capital_yuan:,.0f} 元本金在合格池内等权调仓，成交 {summary['b2_trades']:,} 笔，"
                f"累计佣金 {summary['b2_commission']:,.2f} 元，期末资产 {summary['b2_final_nav']:,.2f} 元。"
                "D4 的扣费后差值同时包含选券和两种组合的交易成本差异。"
            ),
        ]
    md.write_text("\n".join(lines) + "\n", encoding="utf8")
    return path, summary
