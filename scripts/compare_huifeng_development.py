"""Compare development accounts and optionally isolate 128012.SZ on a private copy."""

import argparse
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from quant_cb.config import load
from quant_cb.engine import simulate
from quant_cb.pit import build
from quant_cb.report import annual, metadata
from quant_cb.research import variant_config
from quant_cb.store import Store

CODE = "128012.SZ"
OLD = Path("runs/development-bb9d5eae4f5a.json")
OUTPUT = Path("docs/presign")
EVENT_TABLES = (
    "cb_call",
    "cb_disclosure_clock",
    "terminal",
    "redemption_terms",
    "restructuring",
    "coupon",
    "cb_contract",
    "bond_halt",
)
NAMES = {
    "price": "B3 低价",
    "premium": "B3 低溢价",
    "nocredit": "V-nocredit",
    "frictionless": "候选无摩擦",
    "B2-frictionless": "B2 无摩擦",
    "stress": "D5 压力",
}


def account_values(daily, held, flows, trades, run):
    daily = daily.copy()
    daily["day"] = pd.to_datetime(daily.day).dt.strftime("%Y-%m-%d")
    daily = daily.set_index("day")
    if (
        daily.index[0] != "2019-01-02"
        or daily.index[-1] != "2023-12-29"
        or not daily.index.is_unique
    ):
        raise ValueError(f"{run} 未完整覆盖开发期")
    held = held.loc[held.code.eq(CODE) & held.lots.gt(0)].copy()
    held["day"] = pd.to_datetime(held.day).dt.strftime("%Y-%m-%d")
    held = held.set_index("day")
    flows = flows[flows.code.eq(CODE)]
    trades = trades[trades.code.eq(CODE)]
    trading_cash = float(
        (trades.amount.where(trades.side.eq("sell"), -trades.amount) - trades.fee).sum()
    )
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
        "net_trading_cash_yuan": trading_cash,
        "bond_lifetime_pnl_yuan": trading_cash
        + float(flows.amount.sum())
        + float(held.value.get(daily.index[-1], 0.0)),
        "cagr": float(annual(daily.nav, 20000.0)),
        "payment_day_nav_yuan": float(daily.at["2021-04-27", "nav"]),
        "delist_day_nav_yuan": float(daily.at["2021-04-28", "nav"]),
        "end_nav_yuan": float(daily.nav.iloc[-1]),
    }


def account(root, run):
    path = root / run
    return account_values(
        pd.read_csv(path / "nav.csv"),
        pd.read_csv(path / "holdings.csv", usecols=["day", "code", "lots", "value"]),
        pd.read_csv(path / "cashflows.csv"),
        pd.read_csv(path / "trades.csv", usecols=["code", "side", "amount", "fee"]),
        run,
    )


def restore_events(db, old_db, cutoff):
    """Only this security's dated event/terms rows may change in the private copy."""
    days = [
        s.db.execute("select max(trade_date) from cb_daily").fetchone()[0]
        for s in (db, old_db)
    ]
    if days != [cutoff, cutoff]:
        raise ValueError("归因限于截止日与冻结登记一致的两个物理开发库")
    original, current = old_db.tables(), db.tables()
    changed = []
    db.db.begin()
    try:
        for table in EVENT_TABLES:
            if table not in current:
                if (
                    table in original
                    and old_db.db.execute(
                        f'select count(*) from "{table}" where ts_code=?', [CODE]
                    ).fetchone()[0]
                ):
                    raise ValueError(f"开发切片缺少原有的事件表 {table}")
                continue
            query = f'select * from "{table}" where ts_code=?'
            now = db.db.execute(query, [CODE]).df()
            then = (
                old_db.db.execute(query, [CODE]).df()
                if table in original
                else now.iloc[:0]
            )
            cols = [c for c in now.columns if c != "fetched_at"]
            common = sorted(set(cols) | set(then.columns).difference({"fetched_at"}))
            left = (
                now.reindex(columns=common)
                .astype("string")
                .sort_values(common)
                .reset_index(drop=True)
            )
            right = (
                then.reindex(columns=common)
                .astype("string")
                .sort_values(common)
                .reset_index(drop=True)
            )
            if left.equals(right):
                continue
            if set(then.columns) - set(now.columns):
                raise ValueError(f"{table} 旧表含未映射旧字段")
            db.db.execute(f'delete from "{table}" where ts_code=?', [CODE])
            if len(then):
                db.db.register("old_bond_rows", then)
                try:
                    db.db.execute(
                        f'insert into "{table}" by name select * from old_bond_rows'
                    )
                finally:
                    db.db.unregister("old_bond_rows")
            changed.append(f"{table}（{len(now)}→{len(then)} 行）")
        # These event dates and interest terms may also live in the issue master.
        for col in ("delist_date", "maturity_date", "rate_clause"):
            query = f'select "{col}" from cb_basic where ts_code=?'
            before = old_db.db.execute(query, [CODE]).fetchone()[0]
            after = db.db.execute(query, [CODE]).fetchone()[0]
            if before != after:
                db.db.execute(
                    f'update cb_basic set "{col}"=? where ts_code=?', [before, CODE]
                )
                changed.append(f"cb_basic.{col}")
        db.db.commit()
    except Exception:
        db.db.rollback()
        raise
    if not changed:
        raise ValueError("辉丰事件原值与新值完全一致，无法执行单券归因")
    return changed


def causal_attribution(new_manifest, old, new, frame):
    cfg = load()
    if cfg.digest() != new["config_hash"]:
        raise ValueError("当前配置与开发期登记不一致")
    until = cfg.guard(cfg.backtest.dev_end)
    cutoff = until.strftime("%Y%m%d")
    # Confirm the data hash before restoring records. All updates go to a disposable copy.
    with TemporaryDirectory() as temp:
        shutil.copyfile(
            "data/revalidated_dev/quant_cb.duckdb", Path(temp) / "quant_cb.duckdb"
        )
        db = Store(temp)
        old_db = Store("data", read_only=True)
        try:
            if old_db.snapshot(cutoff) != old["data_hash"]:
                raise ValueError("旧库开发期切片与原登记哈希不同")
            if db.snapshot(cutoff) != new["data_hash"]:
                raise ValueError("开发物理切片与登记哈希不同")
            changes = restore_events(db, old_db, cutoff)
            market = build(db, cfg, until)
        finally:
            db.db.close()
            old_db.db.close()
    affected = frame[frame.old_days_held.gt(0) | frame.new_days_held.gt(0)]
    results, cache = [], {}
    for row in affected.itertuples():
        ref = json.loads(
            (new_manifest.parent / row.new_run / "meta.json").read_text(encoding="utf8")
        )
        effective = variant_config(cfg, ref["variant"])
        score, mode, style = ref["score"], ref["mode"], ref["style"]
        active = effective.for_mode(mode, style)
        current = metadata(active, market, score, mode, style, ref["variant"])
        for key in ("source_hash", "config_hash", "data_config_hash", "costs"):
            if ref[key] != current[key]:
                raise ValueError(f"{row.portfolio} 的 {key} 与新登记不一致")
        simulated = simulate(market, effective, score, mode, style, cache)
        cf = account_values(
            simulated.nav,
            simulated.holdings,
            simulated.cashflows,
            simulated.trades,
            "仅还原辉丰事件",
        )
        huifeng = row.new_end_nav_yuan - cf["end_nav_yuan"]
        direct = row.new_bond_lifetime_pnl_yuan - cf["bond_lifetime_pnl_yuan"]
        other = cf["end_nav_yuan"] - row.old_end_nav_yuan
        if not np.isclose(huifeng + other, row.end_nav_delta_yuan, atol=1e-7, rtol=0):
            raise ValueError(f"{row.portfolio} 归因未与新旧净值差额勾稽")
        results.append(
            {
                "portfolio": row.portfolio,
                "old_nav_yuan": row.old_end_nav_yuan,
                "counterfactual_nav_yuan": cf["end_nav_yuan"],
                "new_nav_yuan": row.new_end_nav_yuan,
                "huifeng_causal_delta_yuan": huifeng,
                "huifeng_direct_pnl_delta_yuan": direct,
                "huifeng_terminal_delta_yuan": row.new_terminal_cash_yuan
                - cf["terminal_cash_yuan"],
                "huifeng_coupon_delta_yuan": row.new_coupon_cash_yuan
                - cf["coupon_cash_yuan"],
                "huifeng_trade_cash_delta_yuan": row.new_net_trading_cash_yuan
                - cf["net_trading_cash_yuan"],
                "reinvestment_and_portfolio_response_yuan": huifeng - direct,
                "other_changes_yuan": other,
                "old_cagr": row.old_cagr,
                "counterfactual_cagr": cf["cagr"],
                "new_cagr": row.new_cagr,
                "huifeng_cagr_delta_pp": (row.new_cagr - cf["cagr"]) * 100,
                "other_cagr_delta_pp": (cf["cagr"] - row.old_cagr) * 100,
                "counterfactual_settlement": cf["terminal_kind"],
                "counterfactual_credit_yuan": cf["terminal_cash_yuan"],
                "counterfactual_snapshot": market.snapshot,
                "new_snapshot": new["data_hash"],
            }
        )
    return pd.DataFrame(results), changes


def compare(old_manifest, new_manifest, output, *, attribution=False):
    manifests = [
        json.loads(p.read_text(encoding="utf-8")) for p in [old_manifest, new_manifest]
    ]
    old, new = manifests
    if old["config_hash"] != new["config_hash"] or set(old["runs"]) != set(new["runs"]):
        raise ValueError("配置哈希或登记的组合不一致")
    if (
        not old.get("passed")
        or not new.get("passed")
        or old["selected"] != new["selected"]
        or set(new["criteria"]) != {f"D{i}" for i in range(1, 8)}
        or old["criteria"] != new["criteria"]
    ):
        raise ValueError("D0–D7 尚未全部通过且与原登记一致，停止归因")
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
    causal, changes = (
        causal_attribution(new_manifest, old, new, frame) if attribution else (None, [])
    )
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
    if causal is not None:
        causal.to_csv(
            output / "development_huifeng_counterfactual.csv",
            index=False,
            encoding="utf-8-sig",
        )
        lines.extend(
            [
                "",
                "## 单券事件反事实归因",
                "",
                "在新开发期物理切片的临时副本中，仅将辉丰的下列事件或条款还原为旧库取值："
                + "、".join(changes)
                + "。使用新登记的同一源码、费用和参数，对任一账簿曾持有辉丰的组合重算。其余组合在两份账簿中均未持有这只券。",
                "",
                "| 组合 | 仅还原辉丰后的期末资产（元） | 辉丰修正的期末效应（元） | 其中该券直接损益差（元） | 其中再投资及组合响应（元） | 其他修订的期末效应（元） | 年化收益（旧 / 仅还原辉丰 / 新） | 辉丰年化影响（百分点） |",
                "|---|---:|---:|---:|---:|---:|---:|---:|",
            ]
        )
        for r in causal.itertuples():
            lines.append(
                f"| {NAMES.get(r.portfolio,r.portfolio)} | {r.counterfactual_nav_yuan:,.4f} | {r.huifeng_causal_delta_yuan:+.4f} | {r.huifeng_direct_pnl_delta_yuan:+.4f} | {r.reinvestment_and_portfolio_response_yuan:+.4f} | {r.other_changes_yuan:+.4f} | {r.old_cagr:.4%} / {r.counterfactual_cagr:.4%} / {r.new_cagr:.4%} | {r.huifeng_cagr_delta_pp:+.5f} |"
            )
        lines.extend(
            [
                "",
                "辉丰修正效应取新账簿减仅还原辉丰后的账簿。直接损益包含该券结算、票息、买卖净现金与期末持仓市值。其余差额为资金再投资与其他持仓对这项修正的响应。其他修订效应取仅还原辉丰后的账簿减原账簿，其中也包含原账簿与新引擎的实现差异。年化按各自 1,214 个交易日的期末资产与 20,000 元期初现金计算。[单券现金流与年化归因](development_huifeng_counterfactual.csv)",
            ]
        )
    (output / "development_huifeng_impact.md").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("new_manifest", type=Path)
    cli.add_argument(
        "--attribution",
        action="store_true",
        help="只对曾持有辉丰的组合模拟单券事件反事实",
    )
    args = cli.parse_args()
    compare(OLD, args.new_manifest, OUTPUT, attribution=args.attribution)
