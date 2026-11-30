"""Compare archived development accounts for 128012.SZ without executing a strategy."""

import argparse
import json
from pathlib import Path

import pandas as pd


CODE = "128012.SZ"
OLD = Path("runs/development-bb9d5eae4f5a.json")
OUTPUT = Path("docs/presign")
NAMES = {
    "price": "B3 低价",
    "premium": "B3 低溢价",
    "nocredit": "V-nocredit",
    "frictionless": "候选无摩擦",
    "B2-frictionless": "B2 无摩擦",
    "stress": "D5 压力",
}


def account(root, run):
    daily = pd.read_csv(root / run / "nav.csv").set_index("day")
    if (
        daily.index[0] != "2019-01-02"
        or daily.index[-1] != "2023-12-29"
        or not daily.index.is_unique
    ):
        raise ValueError(f"{run} 未完整覆盖开发期")
    held = pd.read_csv(
        root / run / "holdings.csv", usecols=["day", "code", "lots", "value"]
    )
    held = held.loc[held.code.eq(CODE) & held.lots.gt(0)].set_index("day")
    flows = pd.read_csv(root / run / "cashflows.csv")
    flows = flows[flows.code.eq(CODE)]
    terminal = flows[
        flows.kind.isin(["default", "redemption_failure", "restructuring"])
    ]
    if len(terminal) > 1:
        raise ValueError(f"{run} 辉丰出现多次终止清偿")
    register = "2021-04-19"
    return {
        "run": run,
        "days_held": len(held),
        "first_held": held.index.min() if len(held) else None,
        "last_held": held.index.max() if len(held) else None,
        "max_lots": float(held.lots.max()) if len(held) else 0.0,
        "register_lots": float(held.lots.get(register, 0.0)),
        "register_bonds": float(held.lots.get(register, 0.0)) * 10,
        "register_value_yuan": float(held.value.get(register, 0.0)),
        "terminal_day": terminal.day.iloc[0] if len(terminal) else None,
        "terminal_kind": terminal.kind.iloc[0] if len(terminal) else None,
        "terminal_cash_yuan": float(terminal.amount.sum()),
        "coupon_cash_yuan": float(flows.loc[flows.kind.eq("coupon"), "amount"].sum()),
        "payment_day_nav_yuan": float(daily.at["2021-04-27", "nav"]),
        "delist_day_nav_yuan": float(daily.at["2021-04-28", "nav"]),
        "end_nav_yuan": float(daily.nav.iloc[-1]),
    }


def compare(old_manifest, new_manifest, output):
    manifests = [
        json.loads(p.read_text(encoding="utf-8")) for p in [old_manifest, new_manifest]
    ]
    old, new = manifests
    if old["config_hash"] != new["config_hash"] or set(old["runs"]) != set(new["runs"]):
        raise ValueError("配置哈希或登记的组合不一致")
    rows = []
    for name in old["runs"]:
        a, b = [
            account(p.parent, m["runs"][name]["run"])
            for p, m in zip([old_manifest, new_manifest], manifests, strict=True)
        ]
        nav_change = b["end_nav_yuan"] - a["end_nav_yuan"]
        paid = b["terminal_cash_yuan"] - a["terminal_cash_yuan"]
        coupon = b["coupon_cash_yuan"] - a["coupon_cash_yuan"]
        residual = nav_change - paid - coupon
        rows.append(
            {
                "portfolio": name,
                **{f"old_{k}": v for k, v in a.items()},
                **{f"new_{k}": v for k, v in b.items()},
                "direct_terminal_delta_yuan": paid,
                "other_huifeng_coupon_delta_yuan": coupon,
                "end_nav_delta_yuan": nav_change,
                "remaining_path_delta_yuan": residual,
            }
        )
    frame = pd.DataFrame(rows)
    frame.to_csv(
        output / "development_huifeng_impact.csv", index=False, encoding="utf-8-sig"
    )
    held_old = frame.loc[frame.old_register_lots.gt(0), "portfolio"].tolist()
    held_new = frame.loc[frame.new_register_lots.gt(0), "portfolio"].tolist()

    def held(names):
        return "、".join(NAMES.get(k, k) for k in names) or "无"

    lines = [
        "# 辉丰转债对开发期各组合的资金影响",
        "",
        f"赎回登记日（2021-04-19）收盘，原账簿持有辉丰转债的组合为{held(held_old)}，修订账簿为{held(held_new)}。两份账簿均取各自已归档的逐日持仓、现金流水及净值。开发期截止 2023-12-29。",
        "",
        "| 组合 | 登记日持仓（旧 → 新，张） | 辉丰终止现金（旧 → 新，元） | 辉丰票息变化（元） | 期末资产（旧 → 新，元） | 期末差额（元） | 其余路径差额（元） |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for r in frame.itertuples():
        lines.append(
            f"| {NAMES.get(r.portfolio, r.portfolio)} | {r.old_register_bonds:.6f} → {r.new_register_bonds:.6f} | {r.old_terminal_cash_yuan:.4f} → {r.new_terminal_cash_yuan:.4f} | {r.other_huifeng_coupon_delta_yuan:+.4f} | {r.old_end_nav_yuan:,.4f} → {r.new_end_nav_yuan:,.4f} | {r.end_nav_delta_yuan:+.4f} | {r.remaining_path_delta_yuan:+.4f} |"
        )
    lines += [
        "",
        "每手 10 张。B2 允许分割持仓，其他组合按各自登记的执行口径。净值为组合总资产，单位元。辉丰直接现金差额为该券新旧终止现金之差，普通票息单列。其余路径差额为期末资产变化扣除上述两项后的余额，包含其他事件、成交数量与时点变化以及资金再投资影响，无法仅凭两次整套运行将其归因于某一事件。",
        "",
        "B1 为指数基准，没有账户持仓或个券清偿流水。D0–D7 为对表中组合的判定，D6 对应 S1–S9。逐组运行号、登记日市值、首次和末次持仓、赎回到账日和摘牌日的组合资产、到账日期及类别见[完整对照](development_huifeng_impact.csv)。",
        "",
        "[发行人赎回与摘牌公告及冻结账簿说明](holdout_rehearsal.md)",
    ]
    (output / "development_huifeng_impact.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("new_manifest", type=Path)
    args = cli.parse_args()
    compare(OLD, args.new_manifest, OUTPUT)
