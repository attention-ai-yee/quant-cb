"""Cash outcomes shared by portfolio accounting and development sample labels."""

from dataclasses import dataclass

import numpy as np
import pandas as pd

from .v1_rules import estimated_price


class SettlementDataError(ValueError):
    def __init__(self, code, reason):
        self.code = code
        self.reason = reason
        super().__init__(f"{code} {reason}")


@dataclass(frozen=True)
class Settlement:
    kind: str
    price: float
    date_proxy: bool = False
    components: dict | None = None


def known_terms(schedules, code, day, pay_date=None, reset_dates=None):
    schedule = schedules.get(code)
    if schedule is None:
        return None
    rows = schedule.loc[:day]
    if reset_dates is not None:
        releases = reset_dates[reset_dates <= day]
        if not releases.empty:
            rows = rows[rows.index > releases[-1]]
    if pd.notna(pay_date) and "pay_date" in rows:
        rows = rows[rows.pay_date.isna() | rows.pay_date.eq(pd.Timestamp(pay_date))]
    return None if rows.empty else rows.iloc[-1]


def evidence(row, name):
    fields = (
        row.get("ann_date"),
        row.get("source_url", row.get("source")),
        row.get("second_url", row.get("source2")),
    )
    return " ".join([name, *(str(value) for value in fields if pd.notna(value))])


def cash_estimate(code, principal, interest, principal_source, interest_source, tax):
    if (
        not pd.notna(principal)
        or not np.isfinite(principal)
        or principal <= 0
        or not pd.notna(interest)
        or not np.isfinite(interest)
        or interest < 0
    ):
        raise SettlementDataError(code, "现金清偿缺少可核实的本金或利息")
    return principal + interest * (1 - tax), {
        "principal_per_bond": principal,
        "interest_per_bond": interest,
        "principal_source": principal_source,
        "interest_source": interest_source,
    }


def restructuring(market, code, day, bonds, tax):
    plan = known_terms(market.restructuring, code, day)
    if plan is None or pd.isna(plan.pay_date):
        raise SettlementDataError(code, "重整清偿缺少已披露的支付安排")
    if day < plan.pay_date:
        return None
    claim, limit, net = (
        plan.claim_per_bond,
        plan.cash_limit_yuan,
        plan.cash_per_bond_net,
    )
    if not np.isfinite(claim) or claim <= 0 or not np.isfinite(limit) or limit <= 0:
        raise SettlementDataError(code, "重整债权或清偿分档资料不完整")
    if bonds > limit / claim:
        raise SettlementDataError(
            code, "重整债权超过全额现金档，缺少非现金资产计价依据"
        )
    if pd.notna(net):
        if not np.isfinite(net) or not 0 <= net <= claim:
            raise SettlementDataError(code, "重整个人实收净额与债权资料冲突")
        return Settlement("restructuring", net)
    principal, interest = plan.get("principal_per_bond"), plan.get("interest_per_bond")
    if pd.isna(principal) or pd.isna(interest):
        raise SettlementDataError(code, "重整清偿缺少个人实收净额及可核实的本金或利息")
    if not np.isclose(principal + interest, claim, atol=1e-8, rtol=0):
        raise SettlementDataError(code, "重整债权本金与利息之和不符")
    price, details = cash_estimate(
        code,
        principal,
        interest,
        evidence(plan, "重整清偿公告"),
        evidence(plan, "重整清偿公告"),
        tax,
    )
    return Settlement("restructuring", price, components=details)


def terminal_settlement(market, cfg, row, code, day, bonds, last_mark):
    """Resolve the amount only when both the event and its disclosure are due."""
    reorganization = row.terminal_kind in {"restructuring"}
    if not (reorganization or row.redemption or row.terminal or row.delist_today):
        return None
    nonpayment = row.terminal_kind in {"default", "delisting"}
    if nonpayment and not row.terminal:
        return None
    if (
        (reorganization or not row.redemption)
        and pd.notna(row.terminal_day)
        and pd.Timestamp(row.terminal_day) > day
    ):
        return None
    tax = cfg.execution.coupon_tax_rate
    if reorganization:
        return restructuring(market, code, day, bonds, tax)
    known_redemption = row.call_status in cfg.risk_events.exit_on_call_status
    if (
        known_redemption
        and not nonpayment
        and pd.notna(row.redemption_day)
        and pd.Timestamp(row.redemption_day) > day
    ):
        return None
    if nonpayment or not (
        row.redemption
        or (row.terminal and row.terminal_kind == "redemption")
        or (row.delist_today and known_redemption)
    ):
        return Settlement("default", last_mark * cfg.execution.recovery_rate_on_default)
    date_proxy = pd.isna(row.redemption_day)
    if pd.notna(row.redeem_price) and row.redeem_price > 0:
        return Settlement("redemption_failure", row.redeem_price, date_proxy)
    plan = known_terms(
        market.redemption_terms,
        code,
        day,
        day if date_proxy else row.redemption_day,
        getattr(market, "redemption_resets", {}).get(code),
    )
    principal = plan.get("principal_per_bond") if plan is not None else None
    interest = plan.get("interest_per_bond") if plan is not None else None
    p_source = i_source = evidence(plan, "赎回公告") if plan is not None else ""
    clause, par = (market.settlement_terms or {}).get(code, (None, None))
    if pd.isna(principal):
        principal, p_source = par, "面值条款"
    if pd.isna(interest):
        effective = day if date_proxy else pd.Timestamp(row.redemption_day)
        try:
            interest = estimated_price(clause, principal, effective, 0) - principal
        except ValueError as exc:
            raise SettlementDataError(code, str(exc)) from None
        i_source = "票面利率条款及计息天数"
    price, details = cash_estimate(code, principal, interest, p_source, i_source, tax)
    return Settlement("redemption_failure", price, date_proxy, details)
