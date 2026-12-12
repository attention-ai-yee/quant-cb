"""Explain a sealed trading day using the same audited fills for the board and Feishu."""

import json
import math
from datetime import date

import pandas as pd

from forward_cb.monthly import account_parts, inspect_day
from quant_cb.config import load
from research_forward.books import ACCOUNTS, read, records, sha

REASONS = {
    "rebalance": "调仓",
    "selection_exit": "调出",
    "E1": "强赎退出",
    "E2": "临近到期",
    "E3": "正股风险",
    "E4": "正股价格过低",
    "E5": "评级下调",
    "E6": "停止交易风险",
    "F1": "上市时间",
    "F2": "交易状态",
    "F3": "价格超出范围",
    "F4": "余额条件",
    "F5": "流动性",
    "F6": "正股风险",
    "F7": "正股价格",
    "F8": "评级条件",
    "F9": "剩余期限",
    "F10": "近到期价格",
    "F11": "强赎限制",
    "score_data": "缺少评分数据",
    "coupon": "票息",
    "redemption_failure": "赎回结算",
    "default": "确认违约",
    "restructuring": "重整结算",
}
FOLLOW = {
    "carry": "续挂",
    "removed": "移除",
    "cancelled": "撤销",
    "replaced": "新单替代",
}


def explain(reason):
    return "、".join(REASONS.get(k, k) for k in reason.split("|"))


def not_filled(outcome, row, buying, execution):
    code, _, follow = outcome.partition("/")
    if code == "cash_shortfall":
        why = "按买入顺序可用现金不足"
    elif code == "signal_unavailable_at_open":
        why = "开盘时信号尚未封存"
    elif code == "capacity":
        why = "持券数、行业或发行人上限"
    elif code != "blocked":
        raise ValueError(f"未识别的模拟订单状态 {code}")
    elif row is None:
        why = "当日无该券行情"
    elif row.after_delist:
        why = "已摘牌"
    elif not row.vol > 0:
        why = "无有效成交量"
    elif not row.open > 0:
        why = "无有效开盘价"
    elif not row.pre_close > 0:
        why = "无有效昨收价"
    elif buying and row.open >= row.pre_close * (1 + execution.price_limit_pct) - 1e-9:
        why = "开盘达到涨停买入限制"
    elif (
        not buying
        and execution.sell_fails_at_limit_down
        and row.open <= row.pre_close * (1 - execution.price_limit_pct) + 1e-9
    ):
        why = "开盘达到跌停卖出限制"
    else:
        why = "开盘受限，具体原因待核查"
    return why + ("，" + FOLLOW[follow] if follow else "")


def verify(folder):
    meta = read(folder / "meta.json")
    if (
        meta["day"] != folder.name
        or not meta.get("hashes")
        or meta["hashes"]
        != {p.name: sha(p) for p in folder.iterdir() if p.name != "meta.json"}
    ):
        raise ValueError("封存日账凭证不符")
    return meta


def read_day(folder):
    """Latest real session in the input chain, including holidays and retained orders."""
    meta = verify(folder)
    day = folder.name
    date.fromisoformat(day)
    state = folder.parents[2]
    manifest = read(state / "forward-inputs" / day / "manifest.json")
    previous = manifest["previous"]
    if (
        manifest["day"] != day
        or date.fromisoformat(previous) >= date.fromisoformat(day)
        or meta["first"] > day
    ):
        raise ValueError("交易日或前交易日不一致")
    prev, orders, positions = None, None, None
    if day != meta["first"]:
        prior = folder.parent / previous
        if verify(prior)["first"] != meta["first"]:
            raise ValueError("信号基期不符")
        prev = pd.read_csv(prior / "accounts.csv").set_index(
            "account", verify_integrity=True
        )
        orders = pd.read_csv(prior / "orders.csv")
        positions = pd.read_csv(prior / "holdings.csv")
    ac, _, _, checks = inspect_day(folder, prev, orders, positions, state)
    if set(ac.index) != set(ACCOUNTS) or any(
        not (c["ledger"] and c["fills"] and c["risk"]) for c in checks
    ):
        raise ValueError(f"{day} 账本、成交或风险核验未通过")
    outcomes = {
        c["account"]: json.loads(c["order_outcomes"])
        for c in checks
        if "order_outcomes" in c
    }
    panel = pd.read_parquet(state / "forward-pit" / (day + ".parquet")).xs(
        pd.Timestamp(day), level="day"
    )
    old_qty = (
        {}
        if positions is None
        else {(r.account, r.code): r.lots for r in positions.itertuples()}
    )
    return build(folder, ac, prev, orders, old_qty, panel, outcomes)


def build(folder, ac, prev, orders, old_qty, panel, outcomes):
    execution = load().execution
    result = {}
    for a, row in ac.iterrows():
        initial = account_parts(a)[1]
        opening = float(prev.at[a, "nav"]) if prev is not None else initial
        nav = float(row.nav)
        if (
            not math.isfinite(opening)
            or opening <= 0
            or not math.isfinite(float(row.max_drawdown))
        ):
            raise ValueError("账户基准或回撤无效")
        result[a] = {
            "nav": nav,
            "cash": float(row.cash),
            "count": int(row["count"]),
            "pnl": nav - opening,
            "daily": nav / opening - 1,
            "cumulative": nav / initial - 1,
            "drawdown": float(row.max_drawdown),
            "stopped": bool(row.stopped),
            "positions": [],
            "fills": [],
            "missed": [],
            "pending": [],
            "flows": [],
        }

    def label(code):
        text = panel.at[code, "name"] if code in panel.index else None
        return {"name": str(text).strip() if pd.notna(text) else code, "code": code}

    qty = {}
    for r in records(folder / "holdings.csv"):
        name, c = r["account"], r["code"]
        qty[name, c] = float(r["lots"])
        if name.startswith("C"):
            result[name]["positions"].append(
                dict(
                    **label(c),
                    lots=int(qty[name, c]),
                    value=float(r["value"]),
                    mark=float(r["mark"]),
                )
            )
    for r in records(folder / "trades.csv"):
        if r["account"].startswith("C"):
            result[r["account"]]["fills"].append(
                dict(
                    **label(r["code"]),
                    side=r["side"],
                    lots=int(float(r["lots"])),
                    price=float(r["price"]),
                    fee=float(r["fee"]),
                    slippage=float(r["slippage"]),
                    amount=float(r["amount"]),
                    signal=r["signal"],
                    reason=explain(r["reason"]),
                )
            )
    for r in records(folder / "cashflows.csv"):
        if r["account"].startswith("C"):
            result[r["account"]]["flows"].append(
                dict(
                    **label(r["code"]),
                    amount=float(r["amount"]),
                    kind=explain(r["kind"]),
                    estimated=r["amount_estimated"].lower() == "true",
                )
            )
    if orders is not None:
        for o in orders.itertuples():
            a, c = o.account, o.code
            if not a.startswith("C"):
                continue
            status = outcomes[a][c]
            delta = o.target - old_qty.get((a, c), 0)
            if status in {"bought", "sold", "at_target"} or not delta:
                continue
            row = panel.loc[c] if c in panel.index else None
            result[a]["missed"].append(
                dict(
                    **label(c),
                    lots=int(abs(delta)),
                    side="buy" if delta > 0 else "sell",
                    signal=o.signal,
                    reason=not_filled(status, row, delta > 0, execution),
                )
            )
    pending = set()
    for r in records(folder / "orders.csv"):
        a, c = r["account"], r["code"]
        if not a.startswith("C"):
            continue
        goal = float(r["target"])
        if (
            r["unit"] != "lots"
            or not goal.is_integer()
            or goal < 0
            or (a, c) in pending
            or date.fromisoformat(r["signal"]) > date.fromisoformat(folder.name)
        ):
            raise ValueError("待执行指令重复、单位或日期错误")
        pending.add((a, c))
        delta = goal - qty.get((a, c), 0.0)
        if delta:
            result[a]["pending"].append(
                dict(
                    **label(c),
                    side="buy" if delta > 0 else "sell",
                    lots=int(abs(delta)),
                    signal=r["signal"],
                    carry=r["signal"] != folder.name,
                    reason=explain(r["reason"]),
                )
            )
    return result


def side(row):
    return "买入" if row["side"] == "buy" else "卖出"


def render(accounts):
    lines = ["金额单位为元，模拟成交价已含滑点，佣金另计。"]
    for a in ACCOUNTS:
        if not a.startswith("C"):
            continue
        r = accounts[a]
        title = f"\n{a}　资产 {r['nav']:,.2f}　现金 {r['cash']:,.2f}"
        if r["stopped"]:
            title += "　已触发安全停止"
        block = [
            title,
            f"今日 {r['pnl']:+,.2f}（{r['daily']:+.2%}）　累计 {r['cumulative']:+.2%}　最大回撤 {r['drawdown']:.2%}",
        ]
        for t in r["fills"]:
            block.append(
                f"已{side(t)} {t['name']} {t['code']} {t['lots']}手 × {t['price']:.6f}，佣金 {t['fee']:.2f}（{t['reason']}，信号 {t['signal']}）"
            )
        for m in r["missed"]:
            block.append(
                f"未成交 · {side(m)} {m['name']} {m['code']} {m['lots']}手（{m['reason']}，信号 {m['signal']}）"
            )
        if not (r["fills"] or r["missed"]):
            block.append("今日无模拟成交，无未完成的到期指令。")
        for f in r["flows"]:
            block.append(
                f"{f['kind']} {f['name']} {f['amount']:+.2f}"
                + ("（估算）" if f["estimated"] else "")
            )
        holdings = "、".join(f"{h['name']}×{h['lots']}手" for h in r["positions"])
        block.append(f"持仓 {r['count']} 只　{holdings}" if holdings else "收盘空仓")
        for o in r["pending"]:
            action = "续挂" if o["carry"] else "待"
            block.append(
                f"{action}{side(o)} {o['name']} {o['code']} {o['lots']}手（{o['reason']}）"
            )
        if not r["pending"]:
            block.append("下一交易日无挂单")
        lines.append("\n".join(block))
    lines.append(
        "基准资产（元）　"
        + "　".join(
            f"{a} {accounts[a]['nav']:,.2f}" for a in ACCOUNTS if a.startswith("B")
        )
    )
    return lines
