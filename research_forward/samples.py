"""Prospective research only. Build outcomes from the sealed forward stream, never a history DB."""

from dataclasses import dataclass
from datetime import date
from types import SimpleNamespace

import numpy as np
import pandas as pd

from forward_cb.feed import check_batch
from forward_cb.terminal import checked_settlement
from quant_cb.announcements import coupon_schedule
from quant_cb.engine import executable
from quant_cb.settlement import SettlementDataError

from .books import read, records

START = date(2027, 1, 1)
HORIZONS = (1, 2, 4)
CREDIT_DAYS = 20
QUOTE_COLUMNS = [
    "open",
    "close",
    "pre_close",
    "vol",
    "listed_days",
    "after_delist",
    "delist_today",
    "terminal",
    "terminal_day",
    "terminal_kind",
    "call_status",
    "redemption",
    "redemption_day",
    "redeem_price",
    "rating",
    "industry",
]
C1 = ("C1-20k", "C1-40k")


@dataclass
class Archive:
    sessions: pd.DatetimeIndex
    weeks: pd.DatetimeIndex
    features: pd.DataFrame
    scores: pd.Series
    index: pd.Series
    quotes: dict
    coupons: dict
    settlements: dict
    weights: dict


def read_week(folder, names):
    """Restore exact ordinal fractions from the archive's 15-decimal JSON and missing counts."""
    quality = read(folder / "feature-quality.json")
    ranks = read(folder / "feature-ranks.json")
    if len(quality) != len(names) or {row["feature"] for row in quality} != set(names):
        raise ValueError(f"{folder.name} 缺少特征质量记录")
    x = pd.DataFrame.from_dict(ranks, orient="index", dtype=float)
    if ranks and (set(x.columns) != set(names) or x.isna().any().any()):
        raise ValueError(f"{folder.name} 特征集合错误")
    x = x.reindex(columns=names).sort_index()
    for row in quality:
        name = row["feature"]
        n = len(ranks) - int(row["missing_count"])
        if row["eligible_count"] != len(ranks) or not 0 <= n <= len(ranks):
            raise ValueError(f"{folder.name} 特征数量不符")
        # rank(method="average") has half-integer steps, missing values have rank 0.5.
        denom = 2 * max(n - 1, 1)
        restored = np.rint(x[name] * denom) / denom
        if (
            not np.allclose(restored, x[name], atol=2e-14, rtol=0)
            or not restored.between(0, 1).all()
            or (n <= 1 and not restored.eq(0.5).all())
        ):
            raise ValueError(f"{folder.name} {name} 不是已登记的百分位特征")
        x[name] = restored
    snapshot = records(folder / "weekly_snapshot.csv")
    scores = records(folder / "model_scores.csv")
    stored = {r["code"]: float(r["prediction"]) for r in scores}
    if (
        any(r["day"] != folder.name for r in snapshot + scores)
        or len(stored) != len(scores)
        or len(snapshot) != len(x)
        or {r["code"] for r in snapshot} != set(x.index)
        or any(
            not np.isclose(
                stored.get(r["code"], np.nan),
                float(r["model_score"]),
                atol=1e-12,
                rtol=0,
            )
            for r in snapshot
        )
    ):
        raise ValueError(f"{folder.name} 周截面和打分记录不一致")
    prediction = pd.Series(stored, dtype=float).reindex(x.index)
    if not np.isfinite(prediction).all():
        raise ValueError(f"{folder.name} 非有限模型分")
    return x, prediction


def add_disclosures(market, batch, day, cfg):
    """Preserve successive as-observed schedules. Never backdate a later batch."""
    for name in ("redemption_terms", "restructuring", "cb_call"):
        path = batch / (name + ".parquet")
        if not path.exists():
            continue
        df = pd.read_parquet(path)
        if df.empty:
            continue
        announced = pd.to_datetime(df.ann_date.astype(str), format="%Y%m%d")
        if announced.isna().any() or announced.gt(day).any():
            raise ValueError(f"{day} 事件披露日期无效")
        available = (announced + np.timedelta64(cfg.announcement_lag_days, "D")).clip(
            lower=day
        )
        if name == "cb_call":
            resets = available[df.is_call.isin(cfg.universe.clear_on_call_status)]
            for code, group in resets.groupby(df.ts_code):
                prior = market.redemption_resets.get(code, pd.DatetimeIndex([]))
                market.redemption_resets[code] = prior.union(pd.DatetimeIndex(group))
            continue
        df["pay_date"] = pd.to_datetime(df.pay_date.astype(str), format="%Y%m%d")
        df["available_date"] = available
        plans = getattr(market, name)
        for code, group in df.groupby("ts_code"):
            frame = group.set_index("available_date")
            if code in plans:
                frame = pd.concat([plans[code], frame])
            plans[code] = frame.sort_index(kind="stable")


def coupon_records(basic, calendar, day):
    dates = pd.DatetimeIndex(
        pd.to_datetime(
            calendar.loc[calendar.is_open.astype(str).eq("1"), "cal_date"].astype(str)
        )
    ).sort_values()
    if day not in dates or dates[-1] <= day or not dates.is_unique:
        raise ValueError(f"{day} 当日归档日历无法确定下一次开盘")
    following = dates[dates.get_loc(day) + 1]
    # Filter before parsing so old, inactive issues do not enter the label calculation.
    ends = "|".join(pd.date_range(day, following, inclusive="left").strftime("%Y%m%d"))
    possible = basic.loc[basic.rate_clause.str.contains(r"-(?:" + ends + ")", na=False)]
    schedule = coupon_schedule(possible, dates)
    schedule = schedule.loc[schedule.record_date.eq(day.strftime("%Y%m%d"))]
    if schedule.ts_code.duplicated().any():
        raise ValueError(f"{day} 重复付息记录")
    return {
        (day, r.ts_code): (pd.Timestamp(r.pay_date), r.gross)
        for r in schedule.itertuples()
    }


def actual_weights(books, stamp):
    rows = records(books.folder(stamp) / "holdings.csv")
    accounts = books.accounts(stamp)
    out = {}
    for name in C1:
        acct = accounts[name]
        values = [r for r in rows if r["account"] == name]
        amounts = {r["code"]: float(r["value"]) for r in values}
        nav = float(acct["nav"])
        if (
            len(amounts) != len(values)
            or len(values) != int(acct["count"])
            or any(r["day"] != stamp for r in values)
            or not nav > 0
            or any(not v > 0 for v in amounts.values())
            or not np.isclose(
                sum(amounts.values()) + float(acct["cash"]), nav, atol=1e-6, rtol=0
            )
        ):
            raise ValueError(f"{stamp} {name} 研究持仓无法与封存日账核对")
        out[name] = pd.Series(amounts, dtype=float) / nav
    return out


def from_books(books, cfg):
    if date.fromisoformat(books.days[0]) < START:
        raise ValueError("研究输入跨越允许起点")
    names = [c for g in cfg.model_v2["features"].values() for c in g]
    market = SimpleNamespace(
        redemption_resets={}, restructuring={}, redemption_terms={}, settlement_terms={}
    )
    frames, scores, prices, quotes, coupons, settlements, weights = (
        {},
        {},
        {},
        {},
        {},
        {},
        {},
    )
    for stamp in books.days:
        day = pd.Timestamp(stamp)
        folder = books.folder(stamp)
        batch = books.state / "forward-inputs" / stamp
        check_batch(batch)
        index = pd.read_parquet(batch / "index_daily.parquet")
        result = index.loc[
            index.ts_code.eq("000832.CSI")
            & index.trade_date.astype(str).eq(day.strftime("%Y%m%d")),
            "close",
        ]
        if len(result) != 1 or not np.isfinite(result.iloc[0]) or result.iloc[0] <= 0:
            raise ValueError(f"{day} B1 基准不完整")
        prices[day] = float(result.iloc[0])
        basic = pd.read_parquet(batch / "cb_basic.parquet")
        calendar = pd.read_parquet(batch / "announced_calendar.parquet")
        coupons.update(coupon_records(basic, calendar, day))
        add_disclosures(market, batch, day, cfg)
        panel = books.panel(stamp, QUOTE_COLUMNS)
        due = (
            panel.terminal
            | panel.delist_today
            | panel.redemption
            | panel.terminal_kind.eq("restructuring")
        )
        if due.any():
            terms = pd.read_parquet(
                batch / "cb_contract.parquet", columns=["ts_code", "par"]
            )
            clauses = basic.set_index("ts_code", verify_integrity=True).rate_clause
            market.settlement_terms = {
                r.ts_code: (clauses.get(r.ts_code), r.par) for r in terms.itertuples()
            }
        for row in panel.itertuples():
            code = row.Index
            quotes.setdefault(code, {})[day] = row
        for code in panel.index[due]:
            row = quotes[code][day]
            try:
                # A default loss needs the sample's last mark. It is calculated in price_label.
                paid = checked_settlement(market, cfg, row, code, day, 1, 1.0)
                if paid is not None:
                    if paid.kind == "default" and not (
                        row.terminal_kind == "default" and row.terminal
                    ):
                        raise SettlementDataError(code, "未确认违约")
                    settlements[day, code] = paid
            except SettlementDataError:
                settlements[day, code] = "unknown"
        if books.meta[stamp]["week_end"]:
            x, p = read_week(folder, names)
            if not x.index.isin(panel.index).all():
                raise ValueError(f"{day} 周截面缺行情")
            frames[day], scores[day] = x, p
        if books.meta[stamp]["month_end"]:
            weights[day] = actual_weights(books, stamp)
    return Archive(
        pd.DatetimeIndex(prices.keys()),
        pd.DatetimeIndex(frames.keys()),
        pd.concat(frames, names=["day", "code"]),
        pd.concat(scores, names=["day", "code"]),
        pd.Series(prices),
        quotes,
        coupons,
        settlements,
        weights,
    )


def price_label(archive, cfg, code, start, end):
    """Cumulative next-open to next-open return. Sale precedes coupon registration."""
    days = archive.sessions
    if end >= len(days):
        return np.nan, pd.NaT, "window_censored"
    history = archive.quotes.get(code, {})
    entry = history.get(days[start])
    if entry is None:
        return np.nan, pd.NaT, "quote_missing"
    if not executable(entry, True, cfg):
        return np.nan, days[start], "entry_untradable"
    income = 0.0
    mark = entry.open
    known = days[start]
    for j in range(start, len(days)):
        day = days[j]
        row = history.get(day)
        if row is None:
            return np.nan, pd.NaT, "quote_missing"
        if j >= end and executable(row, False, cfg):
            value, reason = row.open, ("open" if j == end else "delayed_open")
            break
        if (day, code) in archive.coupons:
            pay, gross = archive.coupons[day, code]
            income += gross * (1 - cfg.execution.coupon_tax_rate)
            known = max(known, pay)
        if row.close > 0 and row.vol > 0:
            mark = row.close
        paid = archive.settlements.get((day, code))
        if paid == "unknown":
            return np.nan, pd.NaT, "settlement_unknown"
        if paid is not None:
            value = (
                mark * cfg.execution.recovery_rate_on_default
                if paid.kind == "default"
                else paid.price
            )
            reason = paid.kind + ("_estimated" if paid.components else "")
            break
    else:
        return np.nan, pd.NaT, "exit_pending"
    if known > days[-1]:
        return np.nan, pd.NaT, "coupon_pending"
    y = (value + income) / entry.open - 1
    if not np.isfinite(y) or y < -1:
        raise ValueError(f"{code} 标签无效")
    return y, max(day, known), reason


def credit_label(archive, ratings, code, signal):
    days = archive.sessions
    due = signal + CREDIT_DAYS
    if due >= len(days):
        return np.nan, pd.NaT, "window_censored"
    history = archive.quotes[code]
    base = ratings.get(history[days[signal]].rating)
    if base is None:
        return np.nan, days[signal], "rating_unknown"
    gap = False
    for day in days[signal + 1 : due + 1]:
        row = history.get(day)
        if row is None:
            gap = True
            continue
        if row.terminal_kind == "default" and row.terminal:
            return 1.0, day, "confirmed_default"
        if ratings.get(row.rating, base) > base:
            return 1.0, day, "downgrade"
        if row.delist_today or row.after_delist or row.terminal or row.redemption:
            return np.nan, day, "competing_exit"
        gap |= row.rating not in ratings
    if gap:
        return np.nan, days[due], "incomplete_history"
    return 0.0, days[due], "no_event"


def labels(archive, cfg):
    ratings = {name: i for i, name in enumerate(cfg.universe.rating_order)}
    days, weeks = archive.sessions, archive.weeks
    if (
        not days.is_monotonic_increasing
        or not days.is_unique
        or not weeks.is_monotonic_increasing
        or not weeks.is_unique
        or not weeks.isin(days).all()
        or not archive.features.index.is_unique
        or not archive.features.index.get_level_values("day").isin(weeks).all()
    ):
        raise ValueError("研究截面日期或交易日历无效")
    idx = days.get_indexer(weeks)
    rows = []
    codes = archive.features.index
    for i, day in enumerate(weeks):
        pool = codes[codes.get_level_values("day") == day].get_level_values("code")
        for code in pool:
            for h in HORIZONS:
                due = idx[i + h] + 1 if i + h < len(idx) else len(days)
                result = price_label(archive, cfg, code, idx[i] + 1, due)
                rows.append(
                    (
                        day,
                        code,
                        f"return_{h}w",
                        days[due] if due < len(days) else pd.NaT,
                        *result,
                    )
                )
            end = idx[i] + CREDIT_DAYS
            rows.append(
                (
                    day,
                    code,
                    "credit_20d",
                    days[end] if end < len(days) else pd.NaT,
                    *credit_label(archive, ratings, code, idx[i]),
                )
            )
    df = pd.DataFrame(
        rows, columns=["day", "code", "task", "due", "realized", "label_end", "reason"]
    )
    if df.empty:
        raise ValueError("没有合格的新周截面")
    group = df.groupby(["day", "task"])
    # Even a resolved early payoff may not be used until the full cohort is known.
    pending = group.label_end.transform("count").ne(group.label_end.transform("size"))
    df["available"] = (
        pd.concat([group.label_end.transform("max"), df.due], axis=1)
        .max(axis=1)
        .mask(pending)
    )
    return df.set_index(["task", "day", "code"]).sort_index()
