"""Import exchange/issuer announcement ledgers with explicit market-wide coverage."""

import re
from hashlib import sha256
from pathlib import Path

import pandas as pd

from .corrections import revised_coupons

COLUMNS = {
    "cb_call": ["ts_code", "ann_date", "is_call", "call_date", "call_price_tax"],
    "coupon": ["ts_code", "ann_date", "record_date", "pay_date", "gross"],
    "terminal": ["ts_code", "ann_date", "event_date", "kind"],
    "bond_halt": ["ts_code", "ann_date", "event_date", "action"],
}


def import_ledger(store, cfg, kind, file, since, until, source, partial=False):
    if kind not in COLUMNS or not source.strip():
        raise ValueError("指定公告类型和数据来源")
    lo, hi = (cfg.guard(d).strftime("%Y%m%d") for d in (since, until))
    if lo > hi:
        raise ValueError("覆盖区间无效")
    df = pd.read_csv(file, dtype=str)
    absent = set(COLUMNS[kind]) - set(df.columns)
    if absent:
        raise ValueError(f"公告缺少列 {sorted(absent)}")
    for c in COLUMNS[kind]:
        if c.endswith("_date"):
            df[c] = pd.to_datetime(df[c], format="mixed", errors="raise").dt.strftime(
                "%Y%m%d"
            )
    if not df.ts_code.str.fullmatch(r"\d{6}\.(SH|SZ)").fillna(False).all():
        raise ValueError("转债代码格式无效")
    if not df.ann_date.between(lo, hi).fillna(False).all():
        raise ValueError("公告日期超出声明的覆盖区间")
    if partial:
        if kind == "coupon":
            raise ValueError("零散票息不得替换完整票息日程")
        for col in ("source_url", "second_url"):
            if (
                col not in df
                or not df[col].str.startswith("https://").fillna(False).all()
            ):
                raise ValueError("逐条核对的公告必须保留两个来源链接")
        if df.source_url.eq(df.second_url).any():
            raise ValueError("公告来源相同")
    if kind == "bond_halt" and (
        not df.action.isin(["suspend", "resume", "stop"]).all()
        or df.event_date.isna().any()
        or (df.event_date < df.ann_date).any()
    ):
        raise ValueError("停复牌类型或生效日期无效")
    if kind == "coupon" and (
        df[["gross", "record_date", "pay_date"]].isna().any().any()
        or (pd.to_numeric(df.gross) <= 0).any()
        or (df.ann_date > df.record_date).any()
        or (df.record_date >= df.pay_date).any()
    ):
        raise ValueError("无效的付息金额或日期")
    if kind == "cb_call":
        allowed = (
            cfg.universe.block_new_on_call_status + cfg.universe.clear_on_call_status
        )
        if not df.is_call.isin(allowed).all():
            raise ValueError("赎回状态未映射到设计文档的枚举")
        priced = df.call_price_tax.dropna()
        if (pd.to_numeric(priced) <= 0).any():
            raise ValueError("赎回价必须为正")
    if kind == "terminal" and (
        not df.kind.isin(["default", "redemption", "delisting"]).all()
        or df.event_date.isna().any()
        or (df.event_date < df.ann_date).any()
    ):
        raise ValueError("终止公告类型或日期无效")
    # Use the same canonical columns for supplier and imported calls.
    timed = partial and kind == "cb_call"
    if timed:
        if "signal_asof" not in df:
            df["signal_asof"] = pd.NA
        else:
            df["signal_asof"] = pd.to_datetime(
                df.signal_asof, format="mixed", errors="raise"
            ).dt.strftime("%Y%m%d")
    df = df[COLUMNS[kind] + (["signal_asof"] if timed else [])]
    params = {"source": source, "start_date": lo, "end_date": hi, "ledger": True}
    if partial:
        from .store import TABLES

        params = {
            "source": source,
            "partial": True,
            "sha256": sha256(Path(file).read_bytes()).hexdigest(),
        }
        keys = TABLES[kind][1]
        if df.duplicated(keys).any():
            raise ValueError("逐条公告主键重复")
        if kind in store.tables():
            existing = store.read(kind, hi)
            if timed:
                existing["signal_asof"] = existing.available_date
            existing = existing[df.columns]
            overlap = df.merge(existing, on=keys, suffixes=("", "_old"))
            for field in set(COLUMNS[kind]) - set(keys):
                new, old = overlap[field], overlap[field + "_old"]
                if field == "call_price_tax":
                    new, old = pd.to_numeric(new), pd.to_numeric(old)
                if (new.notna() & old.notna() & ~new.eq(old).fillna(False)).any():
                    raise ValueError("部分公告与已入库记录冲突，须复核")
            df = df.set_index(keys)
            previous = existing.set_index(keys).reindex(df.index)
            df = df.where(df.notna(), previous).reset_index()
    store.put(kind, df, params, "", hi)
    return len(df)


def coupon_schedule(basic, calendar):
    """Parse the dated interest-rate clauses actually observed in cb_basic."""
    days = pd.DatetimeIndex(pd.to_datetime(calendar)).sort_values()
    rows = []
    for r in basic.itertuples():
        for start, end, pct in re.findall(
            r"(\d{8})-(\d{8})[，,]\s*票面利率[:：]\s*([\d.]+)%", str(r.rate_clause)
        ):
            due = pd.Timestamp(end) + pd.DateOffset(days=1)
            # Only infer regular, independent annual coupons. The final interest
            # component is normally included in the announced redemption cash.
            if due != pd.Timestamp(start) + pd.DateOffset(
                years=1
            ) or due >= pd.Timestamp(r.maturity_date):
                continue
            idx = days.searchsorted(due)
            if (
                idx == 0
                or idx >= len(days)
                or days[idx - 1] < pd.Timestamp(r.list_date)
            ):
                continue
            if pd.notna(r.delist_date) and days[idx] > pd.Timestamp(r.delist_date):
                continue
            rows.append(
                {
                    "ts_code": r.ts_code,
                    "ann_date": r.list_date,
                    "record_date": days[idx - 1].strftime("%Y%m%d"),
                    "pay_date": days[idx].strftime("%Y%m%d"),
                    "gross": float(pct),
                }
            )
    return pd.DataFrame(rows, columns=COLUMNS["coupon"])


def coupon_inputs(store, basic, cal, end):
    """Use a supplied announcement ledger, or derive the contractual annual schedule."""
    if "coupon" in store.tables():
        return store.read("coupon", end), "公告台账"
    if basic.empty or cal.empty or "rate_clause" not in basic:
        return pd.DataFrame(columns=COLUMNS["coupon"]), "缺少票息条款"
    days = cal.loc[cal.is_open.astype(str) == "1", "cal_date"]
    return revised_coupons(coupon_schedule(basic, days), end), "发行条款推算"
