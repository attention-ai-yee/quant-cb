"""Reconcile terminal cash flows and the tax basis actually used for each position."""

import numpy as np
import pandas as pd

TREATMENTS = {
    "redemption_failure": "持有至赎回/到期结算",
    "default": "按摘牌或终止的模型回收率结算",
    "restructuring": "按重整方案实际现金清偿",
}
BASIS = (
    "principal_per_bond",
    "interest_per_bond",
    "principal_source",
    "interest_source",
)


def settlements(result, market, execution):
    flows = result.cashflows[result.cashflows.kind.isin(TREATMENTS)].copy()
    keys = pd.MultiIndex.from_frame(flows[["day", "code"]])
    if not keys.is_unique:
        raise ValueError("同一交易日同一只券存在重复终止结算")
    flows["treatment"] = flows.kind.map(TREATMENTS)
    for i, flow in flows[flows.kind.eq("default")].iterrows():
        row = market.panel.loc[(flow.day, flow.code)]
        if row.terminal and row.terminal_kind == "default":
            flows.at[i, "treatment"] = "已公告违约，按模型回收率结算"

    events = result.events.set_index(["day", "code"]).reason
    redemption = events[events.str.startswith("估算结算", na=False)]
    restructuring = events[events.eq("restructuring_net_estimated")]
    for signals, kind in [
        (redemption, "redemption_failure"),
        (restructuring, "restructuring"),
    ]:
        if (
            not signals.index.is_unique
            or not signals.index.isin(keys[flows.kind.eq(kind)]).all()
        ):
            raise ValueError("估算诊断未对应唯一的相应结算现金流")
    flows["diagnosis"] = redemption.reindex(keys, fill_value="").to_numpy()
    flags = flows.diagnosis.str.extract(r"^估算结算 日期=([01]) 金额=([01]) (.+)$")
    flows["estimated_date"] = flags[0].eq("1")
    flows["estimated_price"] = flags[1].eq("1")
    if (flows.diagnosis.ne("") != (flows.estimated_date | flows.estimated_price)).any():
        raise ValueError("估算结算缺少日期、金额或事件卖出诊断")
    flows["restructuring_price_estimated"] = keys.isin(restructuring.index)
    flows.loc[flows.restructuring_price_estimated, "treatment"] = (
        "重整按估算税后金额清偿"
    )
    flows.loc[flows.restructuring_price_estimated, "diagnosis"] = (
        "已持有至重整现金清偿，个人税后净额按本金和利息估算"
    )
    flows["estimated_price"] |= flows.restructuring_price_estimated
    flows["net_per_bond_estimate"] = np.nan
    flows["settled_bonds"] = np.nan
    for i, flow in flows[flows.estimated_price].iterrows():
        if any(pd.isna(flow.get(field)) for field in BASIS) or any(
            not str(flow.get(field)).strip()
            for field in ("principal_source", "interest_source")
        ):
            raise ValueError("估算清偿缺少逐张本金、利息或各自来源")
        px = flow.principal_per_bond + flow.interest_per_bond * (
            1 - execution.coupon_tax_rate
        )
        previous = market.sessions[market.sessions < flow.day]
        h = result.holdings
        lots = (
            h.loc[h.day.eq(previous[-1]) & h.code.eq(flow.code), "lots"].sum()
            if len(previous)
            else 0.0
        )
        t = result.trades.loc[
            result.trades.day.eq(flow.day) & result.trades.code.eq(flow.code)
        ]
        bonds = (
            lots + t.lots.where(t.side.eq("buy"), -t.lots).sum()
        ) * execution.lot_bonds
        if (
            bonds <= 0
            or not np.isfinite(px)
            or not np.isclose(flow.amount, px * bonds, atol=1e-8, rtol=1e-12)
        ):
            raise ValueError("估算清偿金额未与实际持仓及税后计算依据勾稽")
        flows.at[i, "net_per_bond_estimate"] = px
        flows.at[i, "settled_bonds"] = bonds
    for field in BASIS:
        if field not in flows:
            flows[field] = pd.NA
    return flows


def settlement_summary(ledger):
    redemption = ledger.kind.eq("redemption_failure")
    restructuring = ledger.kind.eq("restructuring")
    estimated = ledger.estimated_price
    dated = ledger.estimated_date
    result = {
        "restructuring": int(restructuring.sum()),
        "disclosed_default": int(
            ledger.treatment.eq("已公告违约，按模型回收率结算").sum()
        ),
        "other_model_recovery": int(ledger.treatment.eq(TREATMENTS["default"]).sum()),
        "estimated_date_only": int((dated & ~estimated).sum()),
        "estimated_price_only": int((redemption & estimated & ~dated).sum()),
        "estimated_both": int((dated & estimated).sum()),
        "estimated_total": int((redemption & (estimated | dated)).sum()),
    }
    for name, mask in {
        "verified_net": (redemption | restructuring) & ~estimated,
        "estimated_net": estimated,
        "redemption_estimated": redemption & estimated,
        "restructuring_estimated": restructuring & estimated,
        "restructuring_verified": restructuring & ~estimated,
        "zhongzhuang_estimated": restructuring
        & estimated
        & ledger.code.eq("127033.SZ"),
    }.items():
        result[f"{name}_count"] = int(mask.sum())
        result[f"{name}_yuan"] = float(ledger.loc[mask, "amount"].sum())
    return result
