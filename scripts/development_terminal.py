"""Reconcile development-period terminal events in the independent full snapshot only."""

from decimal import Decimal
from pathlib import Path

import duckdb
import pandas as pd
from development_terminal_sources import HI, SNAP, inventory
from window_terminal import (
    IMPLEMENT,
    MATURITY,
    OUT,
    OUT_FIELDS,
    ROOT,
    documents,
    field_checks,
    lagged,
    read,
)

from quant_cb.announcements import COLUMNS

EVID = Path("reports/public_sources")
EARLIEST = "20181001"


def source_rows():
    return pd.read_csv(EVID / "exits.csv", dtype=str).fillna("").set_index("ts_code")


def classify(row, source):
    if not row.v1:
        return (
            "excluded_private" if row.cb_type == "CB" else "excluded_exchangeable",
            "",
        )
    if not row.last_trade:
        return "not_traded_by_cutoff", ""
    if not row.delist_date:
        return "open_suspended", ""
    if source is None:
        raise ValueError(f"开发期交易范围缺出处 {row.ts_code}")
    reason = source.jsl_reason
    if reason == "正股退市":
        return "delisting", ""
    if reason == "到期":
        return "redemption", MATURITY
    if reason in ("强赎", "低于3千万"):
        return "redemption", IMPLEMENT
    raise ValueError(f"未决的开发期退出原因 {row.ts_code} {reason}")


def prior_evidence():
    cash = pd.read_csv(EVID / "akshare_cash_checks.csv", dtype=str).fillna("")
    t = pd.read_csv(EVID / "akshare_terminal.csv", dtype=str)
    other = pd.read_csv(EVID / "partial_terminal.csv", dtype=str)
    return cash, pd.concat([t, other], ignore_index=True).drop_duplicates()


def notice_field(code, date, k, field, val, first, second, title):
    return {
        "ts_code": code,
        "ann_date": date,
        "kind": k,
        "field": field,
        "value": val,
        "available_after_lag": lagged(date),
        "source": first,
        "source2": second,
        "title": title,
    }


def prepare():
    base = inventory().fillna("")
    exits = source_rows()
    refs = {
        r["SECUCODE"]: r
        for r in read(Path("data/public_notices/em_redemptions.json"))["items"]
    }
    dated = (
        pd.read_csv(EVID / "akshare_dates.csv", dtype=str)
        .fillna("")
        .set_index("ts_code")
    )
    cash, term = prior_evidence()
    manual = pd.read_csv(OUT / "development_terminal_manual.csv", dtype=str)
    with duckdb.connect(str(SNAP), read_only=True) as db:
        names = db.execute(
            "select stk_code,bond_short_name from cb_basic where list_date<=? and bond_short_name is not null",
            [HI],
        ).df()
        names = names.groupby("stk_code").bond_short_name.agg(set).to_dict()
    records = []
    results = []
    for row in base.itertuples():
        c = row.ts_code
        src = exits.loc[c] if c in exits.index else None
        mode, kind = classify(row, src)
        day = row.delist_date
        rows = []
        for m in manual[manual.ts_code.eq(c)].itertuples():
            rows.append(
                notice_field(
                    c,
                    m.ann_date,
                    m.kind,
                    m.field,
                    m.value,
                    m.source,
                    m.source2,
                    m.title,
                )
            )
        if mode == "redemption" or mode == "delisting":
            for r, bodies in documents(
                row, names.get(row.stk_code, set()), since=EARLIEST, until=HI
            ):
                fields = list(
                    field_checks(row, r, bodies, day, kind or mode, refs.get(c), None)
                )
                rows.extend(fields)
            for h in cash[cash.ts_code.eq(c)].itertuples():
                for k, val, src2 in (
                    ("cash_date", h.call_date, h.date_source),
                    ("net", h.call_price_tax, h.gross_source),
                ):
                    if val and src2 and h.issuer_url != src2:
                        rows.append(
                            notice_field(
                                c,
                                h.ann_date,
                                kind,
                                k,
                                val.replace("-", ""),
                                h.issuer_url,
                                src2,
                                "前次核实的发行人赎回与到账公告",
                            )
                        )
            for x in term[term.ts_code.eq(c) & term.event_date.eq(day)].itertuples():
                rows.append(
                    notice_field(
                        c,
                        x.ann_date,
                        kind or mode,
                        "delist",
                        day,
                        x.source_url,
                        x.second_url,
                        "前次核实的摘牌台账",
                    )
                )
            # Supplement missing text-only delist announcements with the dated
            # issuer's *published outcome* and a corroborating structured date.
            if (
                not any(x["field"] == "delist" for x in rows)
                and c in dated.index
                and src is not None
                and src.ts_delist == src.em_delist == dated.loc[c].ak_delist == day
            ):
                for r, bodies in documents(
                    row, names.get(row.stk_code, set()), since=day, until=HI
                ):
                    if "摘牌" in r["title"] and bodies:
                        rows.append(
                            notice_field(
                                c,
                                r["day"].replace("-", ""),
                                kind or mode,
                                "delist",
                                day,
                                next(iter(bodies)),
                                dated.loc[c].em_url,
                                r["title"],
                            )
                        )
                        break
        rows.sort(key=lambda r: (r["ann_date"], r["field"], r["value"]))
        known = {}
        when = {}
        for r in rows:
            key = r["field"]
            if key == "net":
                r["value"] = format(Decimal(r["value"]).normalize(), "f")
            if r["value"] != known.get(key):
                records.append(r)
                known[key] = r["value"]
                when[key] = r["ann_date"]
        results.append(
            {
                "ts_code": c,
                "bond_short_name": row.bond_short_name,
                "v1": row.v1,
                "cb_type": row.cb_type,
                "last_trade": row.last_trade,
                "last_bar": row.last_bar,
                "active_sessions": row.active_sessions,
                "delist_date": day,
                "status": mode,
                "call_status": kind,
                "terminal_known_on": when.get("delist", ""),
                "issuer_cash_date": known.get("cash_date", ""),
                "cash_date_known_on": when.get("cash_date", ""),
                "personal_net": known.get("net", ""),
                "net_known_on": when.get("net", ""),
            }
        )
    result = pd.DataFrame(results)
    led = pd.DataFrame(records, columns=OUT_FIELDS)
    if not result.ts_code.is_unique or set(result.ts_code) != set(base.ts_code):
        raise ValueError("开发期逐券核查集合不完整")
    if set(
        result.loc[result.status.isin(["redemption", "delisting"]), "ts_code"]
    ) != set(exits.index):
        raise ValueError("独立行情核对与公开退出清单不符")
    due = led[led.field.eq("cash_date")].copy()
    due["schedule_known"] = due.available_after_lag.le(due.value)
    timely = due.groupby("ts_code").schedule_known.any()
    if set(timely[timely].index) != set(
        result.loc[result.status.eq("redemption"), "ts_code"]
    ):
        raise ValueError(f"开发期兑付前无可用支付公告: {list(timely[~timely].index)}")
    result.to_csv(OUT / "development_terminal_inventory.csv", index=False)
    led.to_csv(OUT / "development_terminal_ledger.csv", index=False)
    print(result.groupby("status").size().to_dict(), flush=True)
    for status in ["redemption", "delisting"]:
        s = result[result.status == status]
        print(
            status,
            {
                f: s[f].ne("").sum()
                for f in ("terminal_known_on", "issuer_cash_date", "personal_net")
            },
            flush=True,
        )
        for field in ["terminal_known_on", "issuer_cash_date"]:
            print(field, ",".join(s.loc[s[field].eq(""), "ts_code"]), flush=True)


def import_development(store):
    if Path(store.root).resolve() != ROOT.resolve():
        raise ValueError("开发期历史修订仅可导入独立完整库")
    frame = pd.read_csv(OUT / "development_terminal_inventory.csv", dtype=str).fillna(
        ""
    )
    ledger = pd.read_csv(OUT / "development_terminal_ledger.csv", dtype=str)
    if ledger.ann_date.lt(EARLIEST).any() or ledger.ann_date.gt(HI).any():
        raise ValueError("开发期数据越界")
    closed = frame[frame.status.isin({"redemption", "delisting"})].set_index("ts_code")
    terminal = ledger[ledger.field.eq("delist")].copy()
    terminal = (
        terminal.rename(columns={"value": "event_date"})
        .sort_values("ann_date")
        .drop_duplicates(["ts_code", "event_date"])
    )
    terminal["kind"] = terminal.ts_code.map(closed.status)
    if (
        set(terminal.ts_code) != set(closed.index)
        or not terminal.event_date.eq(terminal.ts_code.map(closed.delist_date)).all()
    ):
        raise ValueError("开发期逐券终止日期仍待核对")
    pay = ledger[ledger.field.eq("cash_date")]
    if set(pay.ts_code) != set(closed.index[closed.status.eq("redemption")]):
        raise ValueError("开发期应付证券集合未完成核验")
    existing = store.db.execute(
        "select * exclude(fetched_at) from cb_call where available_date<=?", [HI]
    ).df()
    prior = {(r.ts_code, r.ann_date, r.is_call): r for r in existing.itertuples()}
    rows = {}
    for r in ledger[ledger.field.isin({"cash_date", "net"})].itertuples():
        key = (r.ts_code, r.ann_date, r.kind)
        if key not in rows:
            old = prior.get(key)
            rows[key] = {
                "ts_code": r.ts_code,
                "ann_date": r.ann_date,
                "is_call": r.kind,
                "call_date": old.call_date if old else None,
                "call_price_tax": old.call_price_tax if old else None,
                "signal_asof": old.available_date if old else r.ann_date,
            }
        col = "call_date" if r.field == "cash_date" else "call_price_tax"
        observed = rows[key][col]
        if pd.notna(observed) and Decimal(str(observed)) != Decimal(r.value):
            raise ValueError(
                f"开发期同日已存字段冲突 {key} {col} {observed} / {r.value}"
            )
        rows[key][col] = r.value
    params = {
        "partial": True,
        "snapshot_until": HI,
        "source": "独立库开发期全部退出券发行人双源复核",
    }
    store.put("terminal", terminal[COLUMNS["terminal"]], params, "", HI)
    store.put(
        "cb_call",
        pd.DataFrame(rows.values())[COLUMNS["cb_call"] + ["signal_asof"]],
        params,
        "",
        HI,
    )
    print("开发期终止", len(terminal), "支付公告", len(rows), flush=True)


def import_cash_components(store):
    if Path(store.root).resolve() != ROOT.resolve():
        raise ValueError("结算本金利息仅可导入独立完整库")
    cols = [
        "ts_code",
        "ann_date",
        "pay_date",
        "principal_per_bond",
        "interest_per_bond",
        "gross_per_bond",
    ]
    for period, begin, end in (
        ("development", EARLIEST, HI),
        ("window", "20240102", "20261127"),
    ):
        source = pd.read_csv(OUT / (period + "_cash_components.csv"), dtype=str)
        if source[cols + ["source", "source2"]].isna().any().any():
            raise ValueError(f"{period} 结算证据含空字段")
        for r in source.itertuples():
            if (
                r.source == r.source2
                or not r.source
                or not r.source2
                or not begin <= r.ann_date <= end
            ):
                raise ValueError(f"结算字段缺少来源或日期越界 {r.ts_code}")
            if Decimal(r.principal_per_bond) + Decimal(r.interest_per_bond) != Decimal(
                r.gross_per_bond
            ):
                raise ValueError(f"结算本息组成核对失败 {r.ts_code}")
        group = source.groupby(["ts_code", "ann_date"])
        if group[cols[2:]].nunique(dropna=False).gt(1).any().any():
            raise ValueError(f"{period} 同名支付公告冲突")
        # This table contains only verified components. Each reviewed file owns
        # its entire announcement-date interval, including subsequently withdrawn rows.
        expected = (
            source[cols]
            .drop_duplicates()
            .sort_values(["ts_code", "ann_date"])
            .reset_index(drop=True)
        )
        store.put(
            "redemption_terms",
            expected,
            {
                "ledger": True,
                "start_date": begin,
                "end_date": end,
                "snapshot_until": end,
                "source": period + "发行人已披露本金利息组成",
            },
            "",
            end,
        )
        actual = store.read("redemption_terms", end, begin)[cols].reset_index(drop=True)
        for column in cols[3:]:
            expected[column] = pd.to_numeric(expected[column], errors="raise")
        pd.testing.assert_frame_equal(
            actual, expected, check_dtype=False, check_exact=True
        )
        print(f"{period} 本息拆分已逐行核对 {len(actual)} 条", flush=True)


if __name__ == "__main__":
    prepare()
