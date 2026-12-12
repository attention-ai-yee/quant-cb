"""Evidence gate for forward-only terminal events, including verified late payments."""

import json
from urllib.parse import urlparse

import numpy as np
import pandas as pd

from quant_cb.engine import executable
from quant_cb.settlement import SettlementDataError, terminal_settlement


def verified_events(path, basics, stamp):
    if not path.exists():
        return {}
    doc = json.loads(path.read_text(encoding="utf8"))
    if doc["observed"] != stamp or not doc["verified_by"].strip() or not doc["events"]:
        raise ValueError("终止结算批次缺少观察日或核实人")
    terminal, plans, terms, calls = [], [], [], []
    known = set(basics.ts_code)
    seen = set()
    for event in doc["events"]:
        code, kind = event["ts_code"], event["kind"]
        announcement, effective = event["ann_date"], event["event_date"]
        for d in (announcement, effective):
            if pd.to_datetime(d, format="%Y%m%d").strftime("%Y%m%d") != d:
                raise ValueError(f"{code} 终止日期无效")
        sources = [urlparse(event[k]) for k in ("source_url", "second_url")]
        if (
            code not in known
            or code in seen
            or announcement > stamp
            or kind not in {"redemption", "restructuring", "default"}
            or len({u.hostname for u in sources if u.scheme == "https" and u.hostname})
            != 2
        ):
            raise ValueError(f"{code} 终止结算证据不充分、重复或日期不符")
        seen.add(code)
        base = {
            k: event[k] for k in ("ts_code", "ann_date", "source_url", "second_url")
        }
        terminal.append(dict(base, kind=kind, event_date=effective))
        if kind == "default":
            if event.get("nonpayment_confirmed") is not True:
                raise ValueError(f"{code} 须确认违约，摘牌不能代替违约证据")
            continue
        principal, interest = event["principal_per_bond"], event["interest_per_bond"]
        net = event.get("cash_per_bond_net")
        claim = principal + interest
        if (
            not np.isfinite([principal, interest, claim]).all()
            or principal <= 0
            or interest < 0
            or (net is not None and (not np.isfinite(net) or not 0 <= net <= claim))
        ):
            raise ValueError(f"{code} 清偿金额不合法")
        plan = dict(
            base,
            pay_date=effective,
            principal_per_bond=principal,
            interest_per_bond=interest,
        )
        if kind == "restructuring":
            limit = event["cash_limit_yuan"]
            if not np.isfinite(limit) or limit <= 0:
                raise ValueError(f"{code} 重整现金档无效")
            plans.append(
                dict(
                    plan,
                    claim_per_bond=claim,
                    cash_limit_yuan=limit,
                    cash_per_bond_net=np.nan if net is None else net,
                )
            )
        else:
            terms.append(dict(plan, gross_per_bond=claim))
            decision = event["is_call"]
            if decision not in {"公告到期赎回", "公告实施强赎"} or net == 0:
                raise ValueError(f"{code} 赎回类型或净额无效")
            calls.append(
                dict(
                    ts_code=code,
                    ann_date=announcement,
                    call_date=effective,
                    is_call=decision,
                    call_price_tax=np.nan if net is None else net,
                )
            )
    frames = dict(
        terminal=terminal, restructuring=plans, redemption_terms=terms, cb_call=calls
    )
    return {k: pd.DataFrame(v) for k, v in frames.items() if v}


def unresolved(row, cfg):
    if not (row.delist_today or row.terminal or row.redemption):
        return False
    if row.terminal_kind in {"default", "redemption", "restructuring"}:
        return False
    return row.terminal_kind == "delisting" or not (
        row.redemption or row.call_status in cfg.risk_events.exit_on_call_status
    )


def checked_settlement(market, cfg, row, code, day, bonds, last_mark):
    if unresolved(row, cfg):
        raise SettlementDataError(code, f"{day} 摘牌去向未确认，禁止按违约清零")
    return terminal_settlement(market, cfg, row, code, day, bonds, last_mark)


def check_label_evidence(market, cfg, prices, weeks):
    """Check only instrument-days that may enter frozen weekly labels, including delayed exits."""
    if prices.empty:
        return
    days = market.sessions
    weeks = pd.DatetimeIndex(weeks)
    possible = market.panel.loc[
        market.panel.delist_today | market.panel.terminal | market.panel.redemption
    ]
    for row in possible.itertuples():
        if not unresolved(row, cfg):
            continue
        day, code = row.Index
        if code not in prices.index.get_level_values("code"):
            continue
        sampled = prices.xs(code, level="code").index
        history = market.panel.xs(code, level="code")
        for i, signal in enumerate(weeks[:-1]):
            exit_signal = weeks[i + 1]
            if (
                signal >= day
                or exit_signal >= days[-1]
                or not len(weeks[max(0, i - 3) : i + 1].intersection(sampled))
            ):
                continue
            first = days[days.get_loc(signal) + 1]
            if first not in history.index or not executable(
                history.loc[first], True, cfg
            ):
                continue
            tradable = history.loc[
                (history.index > exit_signal) & (history.index <= day)
            ]
            if not any(executable(r, False, cfg) for r in tradable.itertuples()):
                raise SettlementDataError(code, f"{day} 周标签涉及未确认的终止结算")
