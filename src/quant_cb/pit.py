"""All historical joins are bounded by publication and effective session."""

from dataclasses import dataclass

import numpy as np
import pandas as pd

from .announcements import coupon_inputs
from .strategy import PRIVATE_ISSUE
from .v1_rules import attach_call_rules, disclosure_days


def history(panel, records, by, value, output, effective=None, expiry=None):
    """Revisions take effect on the later of publication and effective date."""
    if records.empty:
        panel[output] = np.nan
        return panel
    records = records.copy()
    records["known"] = pd.to_datetime(records.available_date)
    if effective:
        records["known"] = pd.concat(
            [records.known, pd.to_datetime(records[effective])], axis=1
        ).max(axis=1)
    cols = [by, "known", value] + ([expiry] if expiry else [])
    right = (
        records[cols].dropna(subset=[by, "known"]).sort_values("known", kind="stable")
    )
    left = panel.sort_values("day", kind="stable")
    result = pd.merge_asof(
        left,
        right.rename(columns={value: output}),
        left_on="day",
        right_on="known",
        by=by,
    )
    if expiry:
        expired = result.day > pd.to_datetime(result[expiry])
        result.loc[expired, output] = None
        result.drop(columns=expiry, inplace=True)
    return result.drop(columns="known")


@dataclass
class Market:
    sessions: pd.DatetimeIndex
    panel: pd.DataFrame
    index: pd.DataFrame
    coupons: pd.DataFrame
    snapshot: str
    source: str
    rule_usage: dict | None = None
    settlement_terms: dict | None = None

    def slice(self, day):
        return self.panel.xs(pd.Timestamp(day), level="day").copy()


def build(store, cfg, until, single_day=False):
    cutoff = cfg.guard(until).strftime("%Y%m%d")
    tables = store.tables()

    def read(api, since=""):
        return store.read(api, cutoff, since) if api in tables else pd.DataFrame()

    data_start = cfg.backtest.data_start
    cal = read("trade_cal")
    if cal.empty:
        raise ValueError("交易日历为空，请先运行 data sync")
    all_days = pd.DatetimeIndex(
        pd.to_datetime(cal.loc[cal.is_open.astype(str) == "1", "cal_date"])
    ).sort_values()
    sessions = all_days[all_days >= pd.Timestamp(data_start)]
    if sessions.empty:
        raise ValueError("所选区间没有交易日")
    if single_day and sessions[-1] != pd.Timestamp(until):
        raise ValueError("所选日期非交易日或行情尚未同步")
    window_start = sessions[0].strftime("%Y%m%d")
    bonds = read("cb_basic")
    bars = read("cb_daily", window_start).rename(columns={"ts_code": "code"})
    if bonds.empty or bars.empty:
        raise ValueError("缺少转债基础信息或行情")
    clocks = read("cb_disclosure_clock")
    raw_calls = read("cb_call")
    calls = disclosure_days(raw_calls, cfg.announcement_lag_days, clocks)
    calls = calls[calls.available_date.le(cutoff)].copy() if len(calls) else calls
    # Only decisions enter the event stream. Warnings are calculated from daily prices.
    decisions = (
        cfg.risk_events.exit_on_call_status
        + cfg.universe.clear_on_call_status
        + ["公告强赎"]
    )
    calls = calls[calls.is_call.isin(decisions)].copy() if len(calls) else calls
    if len(calls):
        calls = calls.sort_values(
            ["ts_code", "available_date", "ann_date"], kind="stable"
        )
        cycle = (
            (calls.is_call != calls.groupby("ts_code").is_call.shift())
            .groupby(calls.ts_code)
            .cumsum()
        )
        fields = ["call_date", "call_price_tax"]
        calls[fields] = calls.groupby([calls.ts_code, cycle])[fields].ffill()
    # An announced redemption can settle after the security disappears from the exchange.
    # Extend the valuation rows only with notices already public on the delisting date.
    settlement_after_delist = {}
    if not calls.empty:
        delist = calls.ts_code.map(bonds.set_index("ts_code").delist_date)
        known = calls[delist.notna() & (calls.available_date <= delist)].sort_values(
            "available_date", kind="stable"
        )
        latest = known.drop_duplicates("ts_code", keep="last")
        exit_status = cfg.risk_events.exit_on_call_status + ["公告强赎"]
        settlement_after_delist = (
            latest[latest.is_call.isin(exit_status)]
            .set_index("ts_code")
            .call_date.dropna()
            .to_dict()
        )
    blocks = []
    for row in bonds.itertuples():
        listed = pd.Timestamp(row.list_date)
        days = sessions[sessions >= listed]
        if pd.notna(row.delist_date):
            last = max(
                row.delist_date,
                settlement_after_delist.get(row.ts_code, row.delist_date),
            )
            final_index = sessions.searchsorted(pd.Timestamp(last))
            final_session = (
                sessions[final_index]
                if final_index < len(sessions)
                else pd.Timestamp(last)
            )
            days = days[days <= final_session]
        if days.empty:
            continue
        blocks.append(
            pd.DataFrame(
                {
                    "day": days,
                    "code": row.ts_code,
                    "issuer": row.stk_code,
                    "name": row.bond_short_name,
                    "exchange": row.exchange,
                    "cb_type": row.cb_type,
                    "public_issue": not PRIVATE_ISSUE.search(
                        str(getattr(row, "bond_full_name", ""))
                    ),
                    "listed_days": all_days.searchsorted(days)
                    - all_days.searchsorted(listed)
                    + 1,
                    "years_left": (pd.Timestamp(row.maturity_date) - days).days
                    / 365.25,
                    "issue_rating": row.issue_rating,
                    "delist_today": days
                    == all_days[
                        min(
                            all_days.searchsorted(pd.Timestamp(row.delist_date)),
                            len(all_days) - 1,
                        )
                    ]
                    if pd.notna(row.delist_date)
                    and pd.Timestamp(row.delist_date) <= sessions[-1]
                    else False,
                    "after_delist": days > pd.Timestamp(row.delist_date)
                    if pd.notna(row.delist_date)
                    else False,
                }
            )
        )
    if not blocks:
        raise ValueError("开发期内没有已上市转债")
    panel = pd.concat(blocks, ignore_index=True)
    bars["day"] = pd.to_datetime(bars.trade_date)
    panel = panel.merge(
        bars.drop(columns=["trade_date", "available_date"]),
        on=["code", "day"],
        how="left",
        validate="1:1",
    )
    panel.sort_values(["code", "day"], inplace=True)
    halts = disclosure_days(read("bond_halt"), cfg.announcement_lag_days).rename(
        columns={"ts_code": "code"}
    )
    panel = history(panel, halts, "code", "action", "halt_status", "event_date")
    panel = history(panel, halts, "code", "action", "halt_notice")
    # A dated halt record does not override positive verified trading volume.
    evidence = read("cb_session_check")
    if not evidence.empty:
        evidence["day"] = pd.to_datetime(evidence.trade_date)
        panel = panel.merge(
            evidence.rename(columns={"ts_code": "code", "kind": "session_rule"})[
                ["code", "day", "session_rule", "first_session"]
            ],
            on=["code", "day"],
            how="left",
            validate="1:1",
        )
    else:
        panel["session_rule"] = None
    closed = panel.session_rule.isin(
        ["structured_stop", "two_sources_no_trade"]
    ) | panel.halt_status.isin(["stop", "suspend"])
    panel.loc[closed & panel.vol.isna(), "vol"] = 0
    panel.sort_values(["code", "day"], inplace=True)
    amounts = panel.amount.mask(panel.vol.eq(0), 0.0)
    panel["avg_amount"] = amounts.groupby(panel.code).transform(
        lambda s: s.rolling(20, min_periods=20).mean()
    )
    for api, by, raw, col, eff, exp in [
        ("cb_share", "code", "remain_size", "remain_yuan", "end_date", None),
        ("cb_rating", "code", "rating", "rating", None, None),
        ("cb_call", "code", "is_call", "call_status", None, None),
        ("cb_call", "code", "call_date", "redemption_day", None, None),
        ("cb_call", "code", "call_price_tax", "redeem_price", None, None),
        ("terminal", "code", "event_date", "terminal_day", None, None),
        ("terminal", "code", "kind", "terminal_kind", None, None),
        ("namechange", "issuer", "name", "stock_name", "start_date", "end_date"),
        ("index_member_all", "issuer", "l1_name", "industry", "in_date", "out_date"),
    ]:
        records = calls if api == "cb_call" else read(api)
        if api != "cb_call":
            records = disclosure_days(
                records,
                cfg.announcement_lag_days,
                date_col="publish_date" if api == "cb_share" else "ann_date",
            )
        records = records.rename(columns={"ts_code": by})
        if api == "cb_rating" and not records.empty:
            records = records.sort_values(
                ["rating_date", "rating_com_name"], kind="stable"
            )
        panel = history(panel, records, by, raw, col, eff, exp)
    panel["rating"] = panel.rating.fillna(panel.issue_rating)
    # Before first published balance, issue size is known but conversions may have occurred.
    panel["remain_yi"] = pd.to_numeric(panel.remain_yuan) / 1e8
    panel["redeem_price"] = pd.to_numeric(panel.redeem_price)
    stocks = read("daily", window_start).rename(
        columns={"ts_code": "issuer", "close": "stock_price", "vol": "stock_vol"}
    )
    if not stocks.empty:
        stocks["day"] = pd.to_datetime(stocks.trade_date)
        panel = panel.merge(
            stocks[["issuer", "day", "stock_price", "stock_vol"]],
            how="left",
            on=["issuer", "day"],
            validate="m:1",
        )
    else:
        panel["stock_price"] = panel["stock_vol"] = np.nan
    susp = read("suspend_d", window_start)
    panel["suspended_stock"] = False
    if not susp.empty:
        keys = susp.loc[susp.suspend_type == "S", ["ts_code", "trade_date"]].rename(
            columns={"ts_code": "issuer", "trade_date": "day"}
        )
        keys["day"] = pd.to_datetime(keys.day)
        panel["suspended_stock"] = pd.MultiIndex.from_frame(
            panel[["issuer", "day"]]
        ).isin(pd.MultiIndex.from_frame(keys))
    panel["implied_conv_price"] = (
        100 * panel.stock_price / panel.cb_value.where(panel.cb_value > 0)
    )
    calculated = (panel.close / panel.cb_value.where(panel.cb_value > 0) - 1) * 100
    panel["premium_diff_pp"] = (panel.cb_over_rate - calculated).abs()
    panel["premium"] = panel.cb_over_rate.fillna(calculated)
    panel["call_status"] = panel.call_status.replace({"公告强赎": "公告实施强赎"})
    panel["call_coverage"] = False
    contracts = read("cb_contract")
    if not contracts.empty:
        panel = attach_call_rules(panel, contracts, calls, cfg)
    else:
        panel["f11_new_only"] = False
    panel["stop_notice"] = panel.session_rule.eq("structured_stop")
    previous = panel.day.map(
        pd.Series(sessions.to_series().shift().values, index=sessions)
    )

    def due_on_session(values):
        due = pd.to_datetime(values)
        return due.le(panel.day) & (due.gt(previous) | previous.isna())

    panel["redemption"] = panel.call_status.isin(
        cfg.risk_events.exit_on_call_status
    ) & due_on_session(panel.redemption_day)
    panel["terminal"] = due_on_session(panel.terminal_day)
    panel["stop_notice"] = (
        panel.stop_notice
        | panel.terminal_day.notna()
        | panel.after_delist
        | panel.halt_notice.eq("stop")
    )
    indices = read("index_daily")
    if not indices.empty:
        indices["day"] = pd.to_datetime(indices.trade_date)
        indices = indices.pivot(
            index="day", columns="ts_code", values="close"
        ).sort_index()
    coupon, coupon_source = coupon_inputs(store, bonds, cal, cutoff)
    if not coupon.empty:
        for col in ("record_date", "pay_date", "ann_date"):
            coupon[col] = pd.to_datetime(coupon[col])
        if (coupon.ann_date > coupon.record_date).any() or (
            coupon.pay_date <= coupon.record_date
        ).any():
            raise ValueError("付息公告、登记日或支付日顺序错误")
    clauses = bonds.set_index("ts_code").rate_clause.to_dict()
    par = contracts.set_index("ts_code").par.to_dict() if not contracts.empty else {}
    dev = panel[
        panel.day.ge(pd.Timestamp(cfg.backtest.dev_start))
        & panel.public_issue
        & panel.call_coverage
    ]
    used = (
        calls[calls.available_date.ge(cfg.backtest.dev_start.strftime("%Y%m%d"))]
        if len(calls)
        else calls
    )
    keys = ["ts_code", "ann_date", "is_call"]
    timed_count = (
        len(used.merge(clocks[keys], on=keys)) if len(used) and len(clocks) else 0
    )
    usage = {
        "仅有日期的赎回决定或结算公告（条）": len(used) - timed_count,
        "带时分的赎回决定或结算公告（条）": timed_count,
    }
    retry = read("v1_retry_summary")
    if not retry.empty:
        batch = retry.iloc[-1]
        for col, label in [
            ("windows", "原失败查询窗口（个）"),
            ("issuer_dates", "池内定向复查（发行人日）"),
            ("failed", "定向复查请求失败（个）"),
            ("decisions", "定向复查双源核实实施决定（券日）"),
        ]:
            usage[label] = int(batch[col])
    if "call_ratio" in dev:
        usage.update(
            {
                "按默认比例计算（券）": dev.loc[
                    dev.ratio_default & dev.conversion_active, "code"
                ].nunique(),
                "按条款比例计算（券）": dev.loc[
                    ~dev.ratio_default & dev.conversion_active, "code"
                ].nunique(),
                "行情触发（次）": int(dev.call_trigger.sum()),
                "行情满足强赎条件（券日）": int(dev.call_satisfied.sum()),
                "无新决定的30日禁买（券日，含触发日）": int(dev.call_cooldown.sum()),
                "转股价缺失致判定不明（券日）": int(dev.call_indeterminate.sum()),
            }
        )
    if len(evidence):
        usage.update(
            {
                k: int((dev.session_rule == v).sum())
                for k, v in [
                    ("按停止交易日标记（开发期券日）", "structured_stop"),
                    ("双源无成交（开发期券日）", "two_sources_no_trade"),
                    ("补齐成交（开发期券日）", "restored_trade"),
                ]
            }
        )
        for kind, label in [
            ("structured_stop", "停止交易日吻合"),
            ("two_sources_no_trade", "双源无成交"),
            ("restored_trade", "单源缺行情已补"),
        ]:
            usage[label + "（含预热区间段数）"] = len(
                evidence.loc[
                    evidence.kind.eq(kind), ["ts_code", "first_session"]
                ].drop_duplicates()
            )
    m = Market(
        sessions,
        panel.set_index(["day", "code"]).sort_index(),
        indices,
        coupon,
        "" if single_day else store.snapshot(cutoff),
        "Tushare / AKShare / 发行人公告，付息来源：" + coupon_source,
        usage,
    )
    m.settlement_terms = {c: (clauses.get(c), p) for c, p in par.items()}
    return m


def signal_days(sessions, freq):
    weeks = sessions.to_period("W-FRI")
    closes = sessions[~weeks.duplicated(keep="last")]
    return set(closes[::2] if freq == "biweekly" else closes)
