"""Daily point-in-time inputs. Frozen research data are only opened read-only."""

import hashlib
import json
import os
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd
import requests

from quant_cb.announcements import coupon_schedule
from quant_cb.config import load
from quant_cb.pit import build
from quant_cb.provider import BOND_FIELDS, PROBES
from quant_cb.store import TABLES, Store
from quant_cb.strategy import instrument_mask
from quant_cb.v1_rules import ratio_from_clause

from .continuity import Provider
from .equity_reserve import stocks_for_feed
from .notices import observe
from .terminal import verified_events

BASE = Path("data/window_audit")
FULL_HASH = "43c2a1ab019241c50ddff386f915b306964ca58b0ff2a369c90b6d77fa38da85"
TERMS = "ts_code,list_date,conv_start_date,conv_end_date,call_clause,par"
EM_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def check_batch(path):
    manifest = json.loads((path / "manifest.json").read_text(encoding="utf8"))
    fingerprints = {p.name: file_hash(p) for p in path.glob("*.parquet")}
    if manifest["day"] != path.name or fingerprints != manifest["files"]:
        raise ValueError(f"{path.name} 已归档数据校验失败")


def em_terms():
    params = {
        "reportName": "RPT_BOND_CB_LIST",
        "pageSize": 500,
        "sortColumns": "SECUCODE",
        "sortTypes": 1,
        "columns": "SECUCODE,LISTING_DATE,TRANSFER_START_DATE,REDEEM_CLAUSE,NOTICE_DATE_SH,RECORD_DATE_SH,EXECUTE_START_DATESH,EXECUTE_PRICE_SH,DELIST_DATE",
    }
    rows = []
    for page in range(1, 100):
        response = requests.get(
            EM_URL, params={**params, "pageNumber": page}, timeout=30
        )
        response.raise_for_status()
        result = response.json()["result"]
        rows.extend(result["data"])
        if page >= result["pages"]:
            break
    frame = pd.DataFrame(rows).set_index("SECUCODE")
    if not frame.index.is_unique or len(frame) != result["count"]:
        raise ValueError("东方财富条款分页不完整")
    return frame


def notice_kind(title):
    title = re.sub(r"\s+", "", title)
    if re.search(
        "董事会决议|议案|律师|法律意见|理财|回售|是否|拟不|可能|预计|提示性公告.*条件|前次|尚未|拟提前|拟行使|不确定|届满|未触发",
        title,
    ):
        return None
    if re.search(
        "不(?:予|再|进行|实施|行使|提前|对|选择|有条件){0,3}.{0,16}赎回|放弃.{0,12}赎回权",
        title,
    ):
        return "公告不强赎"
    if re.search("到期.{0,12}(兑付|赎回)", title):
        return "公告到期赎回"
    if re.search(
        "提前赎回|实施.{0,12}赎回|行使.{0,12}赎回权|赎回实施", title
    ) and not re.search("触发|满足条件|期限届满", title):
        return "公告实施强赎"
    return None


def decisions(notices, basic, em, stamp, *, review=None):
    calls, terms, stops, clocks = [], [], [], []
    for item in notices:
        title = item["title"]
        disclosed = (
            pd.Timestamp(item["time"], unit="ms", tz="UTC")
            .tz_convert("Asia/Shanghai")
            .tz_localize(None)
        )
        ann = disclosed.strftime("%Y%m%d")
        if ann > stamp:
            continue
        kind = notice_kind(title)
        stop = bool(
            re.search(r"停止交易|最后一个交易日|最后交易日|终止上市|摘牌", title)
            and not re.search(
                "拟终止|可能|预计|存在.*风险|尚未|不予|不再|是否|申请终止|股票.{0,8}终止上市",
                title,
            )
        )
        if (
            review is not None
            and not (kind or stop)
            and re.search("重整|违约|还本付息|终止上市|摘牌|停止交易|赎回", title)
        ):
            review.append(dict(id=item["id"], reason="非决定或需核实", title=title))
        if not (kind or stop):
            continue
        choices = basic[
            basic.stk_code.str[:6].eq(item["issuer"])
            & basic.list_date.le(ann)
            & (basic.delist_date.isna() | basic.delist_date.ge(ann))
            & basic.cb_type.eq("CB")
        ]
        named = choices[
            choices.bond_short_name.fillna("").map(lambda s: bool(s and s in title))
            | choices.ts_code.str[:6].map(title.__contains__)
        ]
        if named.empty and not re.search("可转换公司债|可转换债|可转债|转债", title):
            if review is not None:
                review.append(dict(id=item["id"], reason="证券对象不明", title=title))
            continue
        choices = named if len(named) else choices
        if choices.empty:
            continue
        if len(choices) != 1:
            raise ValueError(f"公告 {item['id']} 对应多只转债，须核实代码")
        code = choices.ts_code.iloc[0]
        if stop:
            stops.append(
                {"ts_code": code, "ann_date": ann, "event_date": ann, "action": "stop"}
            )
        if not kind:
            continue
        if disclosed != disclosed.normalize():
            clocks.append(
                {
                    "ts_code": code,
                    "ann_date": ann,
                    "is_call": kind,
                    "published_at": disclosed,
                }
            )
        pay = None
        if kind != "公告不强赎" and code in em.index:
            record = em.loc[code]
            published = record.NOTICE_DATE_SH
            if pd.notna(published) and str(published)[:10].replace("-", "") <= stamp:
                if pd.notna(record.EXECUTE_START_DATESH):
                    candidate = str(record.EXECUTE_START_DATESH)[:10].replace("-", "")
                    if candidate >= ann:
                        pay = candidate
                if pay and pd.notna(record.EXECUTE_PRICE_SH):
                    # This is a gross amount. The frozen engine applies the tax to interest only.
                    gross = float(record.EXECUTE_PRICE_SH)
                    if gross >= 100:
                        terms.append(
                            {
                                "ts_code": code,
                                "ann_date": ann,
                                "pay_date": pay,
                                "principal_per_bond": 100.0,
                                "interest_per_bond": gross - 100.0,
                                "gross_per_bond": gross,
                                "source_url": "https://static.cninfo.com.cn/"
                                + item["path"],
                                "second_url": EM_URL + "?reportName=RPT_BOND_CB_LIST",
                            }
                        )
        calls.append(
            {
                "ts_code": code,
                "ann_date": ann,
                "is_call": kind,
                "call_date": pay,
                "call_price_tax": np.nan,
            }
        )
    clock = pd.DataFrame(clocks)
    if not clock.empty:
        clock = clock.sort_values("published_at").drop_duplicates(
            TABLES["cb_disclosure_clock"][1], keep="last"
        )
    return {
        "cb_call": pd.DataFrame(calls),
        "cb_disclosure_clock": clock,
        "redemption_terms": pd.DataFrame(terms),
        "bond_halt": pd.DataFrame(stops),
    }


def closing_values(bars, stamp, provider):
    """The 18:00 close sometimes precedes publication of all valuation fields."""
    values = ["cb_value", "cb_over_rate", "bond_value", "bond_over_rate"]
    traded = bars.vol.gt(0)
    if not traded.any():
        raise ValueError(f"{stamp} 全市场无成交")
    bars = bars.copy()
    bars[values] = (
        bars[values]
        .apply(pd.to_numeric, errors="raise")
        .replace([np.inf, -np.inf], np.nan)
    )
    if bars.loc[traded, values].notna().all().all():
        return bars, 0
    later = provider("cb_daily", {"trade_date": stamp}, BOND_FIELDS)
    keys = ["ts_code", "trade_date"]
    previous = bars.set_index(keys).sort_index()
    current = later.set_index(keys).sort_index()
    if (
        not previous.index.is_unique
        or not current.index.is_unique
        or not previous.index.equals(current.index)
    ):
        raise ValueError(f"{stamp} 补估值时两次行情覆盖冲突")
    for field in ["open", "high", "low", "close", "pre_close", "vol", "amount"]:
        if not np.allclose(
            previous[field], current[field], rtol=0, atol=1e-6, equal_nan=True
        ):
            raise ValueError(f"{stamp} 补估值时原始行情 {field} 冲突")
    before = previous[values].isna()
    supplement = (
        current[values]
        .apply(pd.to_numeric, errors="raise")
        .replace([np.inf, -np.inf], np.nan)
    )
    previous[values] = previous[values].fillna(supplement)
    if previous.loc[previous.vol.gt(0), values].isna().any().any():
        raise ValueError(f"{stamp} 日终估值尚未发布，保留原始行情并等待重试")
    return previous.reset_index(), int((before & previous[values].notna()).sum().sum())


def verify_contract_dates(scoped, em, stamp, provider):
    """Differences in contractual dates must not change any observed tradable day."""
    calendar_windows = {}
    for r in scoped.itertuples():
        if r.ts_code not in em.index or pd.isna(r.conv_start_date):
            raise ValueError(f"转股条款缺少双源核对 {r.ts_code}")
        peer = em.loc[r.ts_code]
        if (
            ratio_from_clause(r.call_clause)[0]
            != ratio_from_clause(peer.REDEEM_CLAUSE)[0]
        ):
            raise ValueError(f"赎回触发比例冲突 {r.ts_code}")
        if pd.isna(peer.TRANSFER_START_DATE):
            raise ValueError(f"东方财富缺少转股起日 {r.ts_code}")
        a, b = sorted(
            [
                str(peer.TRANSFER_START_DATE)[:10].replace("-", ""),
                str(r.conv_start_date),
            ]
        )
        if a == b or a > stamp:
            continue
        # A nominal six-month anniversary and its next open may denote the same first session.
        hi = min((pd.Timestamp(b) - pd.Timedelta(days=1)).strftime("%Y%m%d"), stamp)
        key = (a, hi)
        if key not in calendar_windows:
            days = provider(
                "trade_cal", {"exchange": "SSE", "start_date": a, "end_date": hi}
            )
            if set(days.cal_date) != set(pd.date_range(a, hi).strftime("%Y%m%d")):
                raise ValueError(f"转股起日核验日历不完整 {a} 至 {hi}")
            calendar_windows[key] = days.is_open.astype(str).eq("1").any()
        if calendar_windows[key]:
            raise ValueError(f"转股起日冲突 {r.ts_code}")


def merge_calls(notices, source):
    keys = TABLES["cb_call"][1]
    both = pd.concat([notices, source], ignore_index=True)
    if both.empty:
        return both
    grouped = both.groupby(keys, sort=False)
    if (
        grouped.call_date.nunique().gt(1).any()
        or grouped.call_price_tax.nunique().gt(1).any()
    ):
        raise ValueError("同一赎回公告的付款日期或税后金额冲突")
    # Provider rows may disclose net cash but omit the date, or vice versa.
    return grouped.first().reset_index()


def verify_equities(scoped, bars, stocks, adjustment, suspended, stamp, held=()):
    required = set(
        scoped.loc[
            scoped.ts_code.isin(set(bars.loc[bars.vol.gt(0), "ts_code"]) | set(held)),
            "stk_code",
        ]
    )
    if not suspended.empty:
        if not suspended.trade_date.astype(str).eq(stamp).all():
            raise ValueError(f"{stamp} 停牌日期不符")
        required -= set(suspended.loc[suspended.suspend_type.eq("S"), "ts_code"])
    for table, field in ((stocks, "close"), (adjustment, "adj_factor")):
        if (
            table.ts_code.duplicated().any()
            or not table.trade_date.astype(str).eq(stamp).all()
        ):
            raise ValueError(f"{stamp} 正股 {field} 日期或唯一性错误")
        usable = table.loc[np.isfinite(table[field]) & table[field].gt(0), "ts_code"]
        missing = sorted(required - set(usable))
        if missing:
            raise ValueError(f"{stamp} 正股 {field} 缺失且无停牌证据 {missing[:12]}")


def balance_observations(state, day, lower, provider, *, observed=None):
    """Requery overlapping publication dates without backdating first observations."""
    stamp = day.strftime("%Y%m%d")
    begin = max(
        load().backtest.holdout_end + timedelta(days=1), day - timedelta(days=31)
    )
    start = min(lower, begin.strftime("%Y%m%d"))
    observed = observed or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    if observed < day:
        raise ValueError("余额观察时间早于收盘")
    recent = provider("cb_share", {"start_date": lower, "end_date": stamp})
    overlap = (
        provider("cb_share", {"start_date": start, "end_date": stamp})
        if start < lower
        else recent.iloc[:0]
    )
    keys = TABLES["cb_share"][1]
    response = pd.concat([recent, overlap], ignore_index=True).drop_duplicates(
        [*keys, "remain_size"]
    )
    current = response.loc[response.publish_date.between(start, stamp)].copy()
    if (
        current.duplicated(keys).any()
        or current[keys].isna().any().any()
        or current.end_date.gt(stamp).any()
        or not np.isfinite(current.remain_size.astype(float)).all()
        or current.remain_size.lt(0).any()
    ):
        raise ValueError(f"{day} 余额披露重复、日期或金额异常")
    earlier = [
        pd.read_parquet(p, columns=[*keys, "remain_size"])
        for p in sorted((state / "forward-inputs").glob("*/cb_share.parquet"))
        if start <= p.parent.name.replace("-", "") < stamp
    ]
    late = current.publish_date.lt(lower)
    changed, stale = [], []
    if earlier:
        prior = pd.concat(earlier, ignore_index=True).drop_duplicates(keys, keep="last")
        known = prior.set_index(keys).remain_size
        aligned = known.reindex(pd.MultiIndex.from_frame(current[keys]))
        aligned.index = current.index
        modified = aligned.notna() & current.remain_size.ne(aligned)
        changed = current.loc[modified, [*keys, "remain_size"]].to_dict("records")
        # Older releases arriving after a more recent balance must not roll that balance back.
        obsolete = current.end_date.lt(
            current.ts_code.map(prior.groupby("ts_code").end_date.max()).fillna("")
        )
        stale = current.loc[obsolete & aligned.isna(), [*keys, "remain_size"]].to_dict(
            "records"
        )
        current = current.loc[aligned.isna() & ~obsolete]
        late = late.reindex(current.index)
    current = current.assign(forward_observed=observed.strftime("%Y%m%d"))
    return current, {
        "window_start": start,
        "observed_on": str(observed),
        "received": len(response),
        "daily_rows": len(recent),
        "overlap_rows": len(overlap),
        "new": len(current),
        "late": current.loc[late, keys].to_dict("records"),
        "quarantined_revisions": changed,
        "superseded": stale,
    }


def sync_day(state, day, *, client=None):
    """Archive each source batch once. A failure leaves no published daily input."""
    state = Path(state)
    dest = state / "forward-inputs" / str(day)
    if (dest / "manifest.json").exists():
        check_batch(dest)
        saved = pd.read_parquet(
            dest / "cb_daily.parquet",
            columns=["vol", "cb_value", "cb_over_rate", "bond_value", "bond_over_rate"],
        )
        traded = saved.loc[saved.vol.gt(0)].drop(columns="vol")
        if traded.empty or not np.isfinite(traded.to_numpy(dtype=float)).all():
            raise ValueError(f"{day} 已封存的成交券估值不完整，须登记更正")
        return
    day = pd.Timestamp(day).date()
    stamp = day.strftime("%Y%m%d")
    monitored = state / "market" / str(day)
    if not (monitored / "summary.json").exists():
        raise RuntimeError(f"{day} 缺少已完成行情审计")
    checks = json.loads((monitored / "crosscheck.json").read_text(encoding="utf8"))
    summary = json.loads((monitored / "summary.json").read_text(encoding="utf8"))
    if (
        not checks
        or not all(c["matches"] for c in checks)
        or summary["vwap"]
        or summary["mismatches"]
        or summary.get("invalid", 0)
    ):
        raise ValueError(f"{day} 行情跨源抽查未通过")
    if client is None:
        client = Provider(state)
        client.begin(day)
    provider = client.frame
    cal = provider(
        "trade_cal",
        {
            "exchange": "SSE",
            "start_date": (day - timedelta(days=18)).strftime("%Y%m%d"),
            "end_date": (day + timedelta(days=14)).strftime("%Y%m%d"),
        },
    )
    before = cal.loc[
        (cal.cal_date < stamp) & cal.is_open.astype(str).eq("1"), "cal_date"
    ]
    if (
        before.empty
        or not cal.loc[cal.cal_date.eq(stamp), "is_open"].astype(str).eq("1").any()
    ):
        raise ValueError(f"缺少 {day} 交易日历")
    lower = (pd.Timestamp(before.max()) + pd.Timedelta(days=1)).strftime("%Y%m%d")
    basics = provider(
        "cb_basic",
        {},
        PROBES["cb_basic"][1] + ",conv_start_date,conv_end_date,call_clause,par",
    )
    basics = basics[basics.list_date.notna() & basics.list_date.le(stamp)].copy()
    basics.loc[basics.delist_date.fillna("").gt(stamp), "delist_date"] = None
    # Capture delist dates only once announced/observed. Rows retain their original issuer keys.
    active = basics[basics.delist_date.isna() | basics.delist_date.ge(lower)]
    issuers = set(active.stk_code)
    codes = sorted(active.ts_code)
    bars = pd.read_csv(monitored / "cb_daily.csv", dtype={"trade_date": str})
    try:
        bars, value_fills = closing_values(bars, stamp, provider)
    except ValueError as exc:
        if "补估值时" in str(exc) and "冲突" in str(exc):
            (monitored / "review-required.json").write_text(
                json.dumps({"reason": str(exc)}, ensure_ascii=False), encoding="utf8"
            )
        raise
    indices = pd.read_csv(monitored / "index_daily.csv", dtype={"trade_date": str})
    em = em_terms()
    contracts = basics.loc[:, TERMS.split(",")].copy()
    scoped = active[instrument_mask(active, load().universe)]
    verify_contract_dates(scoped, em, stamp, provider)
    suspended = provider("suspend_d", {"trade_date": stamp})
    stocks = stocks_for_feed(client, day, issuers, suspended)
    adjustment = provider(
        "adj_factor", {"trade_date": stamp}, "ts_code,trade_date,adj_factor"
    )
    prior = (
        state
        / "forward-v1/days"
        / str(pd.Timestamp(before.max()).date())
        / "holdings.csv"
    )
    held = pd.read_csv(prior).code if prior.is_file() else ()
    verify_equities(scoped, bars, stocks, adjustment, suspended, stamp, held)
    bounds = {"start_date": lower, "end_date": stamp}
    ratings = pd.concat(
        [
            provider("cb_rating", {**bounds, "ts_code": ",".join(codes[i : i + 35])})
            for i in range(0, len(codes), 35)
        ],
        ignore_index=True,
    )
    ratings = ratings[ratings.ann_date.between(lower, stamp)]
    sectors = provider("index_member_all", {"is_new": "Y"})
    notices, notice_evidence = observe(state, pd.Timestamp(before.max()).date(), day)
    review = []
    ledgers = decisions(notices, basics, em, stamp, review=review)
    confirmations = (
        Path(os.getenv("QUANT_CB_TERMINALS", "/etc/quant-cb/terminal")) / f"{day}.json"
    )
    verified = verified_events(confirmations, basics, stamp)
    for key, rows in verified.items():
        if key == "cb_call":
            ledgers[key] = merge_calls(ledgers[key], rows)
        elif key == "redemption_terms" and not ledgers[key].empty:
            combined = pd.concat([ledgers[key], rows], ignore_index=True)
            if (
                combined.groupby(["ts_code", "ann_date"])[
                    ["pay_date", "gross_per_bond"]
                ]
                .nunique()
                .gt(1)
                .any()
                .any()
            ):
                raise ValueError("核实金额与原赎回计划冲突")
            ledgers[key] = combined.drop_duplicates(
                ["ts_code", "ann_date"], keep="last"
            )
        else:
            ledgers[key] = rows
    # Prefer disclosed personal net prices when the structured API is available.
    try:
        source = provider("cb_call", bounds)
    except ValueError as exc:
        if "权限" not in str(exc):
            raise
        call_source = "巨潮发行人公告 + 东方财富赎回日程"
    else:
        call_source = "Tushare + 巨潮发行人公告 + 东方财富赎回日程"
        if not source.empty:
            source = source.loc[
                source.ann_date.between(lower, stamp),
                ["ts_code", "ann_date", "is_call", "call_date", "call_price_tax"],
            ]
            ledgers["cb_call"] = merge_calls(ledgers["cb_call"], source)
    balances, balance_audit = balance_observations(state, day, lower, provider)
    symbol_changes = provider("namechange", bounds)
    frames = dict(
        cb_basic=basics[PROBES["cb_basic"][1].split(",")],
        cb_contract=contracts,
        trade_cal=cal[cal.cal_date.between(lower, stamp)],
        cb_daily=bars,
        index_daily=indices,
        daily=stocks[stocks.ts_code.isin(issuers)],
        adj_factor=adjustment[adjustment.ts_code.isin(issuers)],
        cb_rating=ratings,
        cb_share=balances,
        namechange=symbol_changes[symbol_changes.ann_date.between(lower, stamp)],
        suspend_d=suspended,
        index_member_all=sectors[sectors.ts_code.isin(issuers)],
        **ledgers,
    )
    for api in ("cb_daily", "index_daily", "daily", "adj_factor"):
        if frames[api].empty or not frames[api].trade_date.astype(str).eq(stamp).all():
            raise ValueError(f"{api} 收盘数据日期不符")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dest.parent) as tmp:
        batch = Path(tmp) / "batch"
        batch.mkdir()
        frames["announced_calendar"] = cal
        frames["em_redemption"] = em.reset_index()
        for name, data in frames.items():
            if not data.empty:
                data.to_parquet(batch / (name + ".parquet"), index=False)
        manifest = {
            "day": str(day),
            "previous": str(pd.Timestamp(before.max()).date()),
            "redemption_source": call_source,
            "valuation_cells_filled": value_fills,
            "quotes_sha256": file_hash(monitored / "cb_daily.csv"),
            "notices_sha256": file_hash(monitored / "notices.json"),
            "notice_observations_sha256": file_hash(notice_evidence),
            "newly_visible_notices": len(notices),
            "notice_review": review,
            "balance_audit": balance_audit,
            "verified_terminal": json.loads(confirmations.read_text(encoding="utf8"))
            if verified
            else None,
            "provider_fallbacks": [*summary.get("provider_fallbacks", []), *client.log],
            "files": {p.name: file_hash(p) for p in sorted(batch.glob("*.parquet"))},
        }
        (batch / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, sort_keys=True), encoding="utf8"
        )
        batch.rename(dest)


class ForwardStore:
    """Read a bounded frozen base plus daily observed releases, without editing either."""

    def __init__(self, state, day):
        self.base = Store(BASE, read_only=True)
        self.db = self.base.db
        self.db.execute("SET threads = 1")
        self.db.execute("SET memory_limit = '160MB'")
        self.cut = pd.Timestamp(day).strftime("%Y%m%d")
        self.batches = sorted(
            p.parent
            for p in (Path(state) / "forward-inputs").glob("*/manifest.json")
            if p.parent.name <= str(pd.Timestamp(day).date())
        )
        self.bound = load().backtest.holdout_end.strftime("%Y%m%d")
        self.base_names = self.base.tables()
        self.files = {}
        for batch in self.batches:
            for path in batch.glob("*.parquet"):
                if path.stem in TABLES:
                    self.files.setdefault(path.stem, []).append(path)
        self.names = self.base_names | self.files.keys()

    def tables(self):
        return self.names

    def read(self, api, until, since=""):
        if until > self.cut:
            raise ValueError("读取日期超过当日输入")
        frames = []
        if api in self.base_names:
            frames.append(self.base.read(api, min(until, self.bound), since))
        field, keys = TABLES[api]
        for path in self.files.get(api, []):
            observed = path.parent.name.replace("-", "")
            if not since <= observed <= until:
                continue
            f = pd.read_parquet(path, use_threads=False)
            f = f[f[field].notna() & f[field].astype(str).le(until)].copy()
            f["available_date"] = f[field].astype(str)
            # Delay newly collected announcements/terms until visible. PIT slices from
            # previously closed days are sealed separately, including static revisions.
            if api in {
                "cb_rating",
                "cb_share",
                "namechange",
                "cb_call",
                "bond_halt",
                "redemption_terms",
                "terminal",
                "restructuring",
            }:
                f["available_date"] = f.available_date.clip(lower=observed)
                if api == "cb_share" and "forward_observed" in f:
                    f["available_date"] = f.available_date.where(
                        f.available_date.ge(f.forward_observed), f.forward_observed
                    )
            frames.append(f)
            # The same static contracts and constituents are reobserved daily.
            # Compact by original natural key without assuming any release is exhaustive.
            if (
                api in {"cb_basic", "cb_contract", "index_member_all"}
                and len(frames) >= 8
            ):
                frames = [
                    pd.concat(frames, ignore_index=True).drop_duplicates(
                        keys, keep="last"
                    )
                ]
        if not frames:
            return pd.DataFrame()
        rows = pd.concat(frames, ignore_index=True)
        return (
            rows.drop_duplicates(keys, keep="last").sort_values(keys)
            if not rows.empty
            else rows
        )

    def snapshot(self, until):
        hashes = [
            file_hash(p / "manifest.json")
            for p in self.batches
            if p.name.replace("-", "") <= until
        ]
        return hashlib.sha256((" ".join([FULL_HASH, *hashes])).encode()).hexdigest()


def open_store(state, day):
    return ForwardStore(state, day)


def load_market(state, start, day):
    """Build one as-of close, preserving the historical closes consumed by the runner."""
    day = pd.Timestamp(day).date()
    start = pd.Timestamp(start).date()
    root = Path(state)
    store = open_store(root, day)
    try:
        manifest = root / "forward-inputs" / str(day) / "manifest.json"
        if not manifest.is_file():
            raise ValueError(f"{day} 尚未同步完整前向数据")
        cfg = load()
        earliest = min(start, day) - timedelta(days=140)
        # Rolling/PIT joins need warmup, whereas listing age counts use the complete calendar.
        period = cfg.backtest.model_copy(
            update={"data_start": earliest, "dev_start": start, "dev_end": day}
        )
        market = build(
            store, cfg.model_copy(update={"backtest": period}), day, single_day=True
        )
        market.snapshot = store.snapshot(day.strftime("%Y%m%d"))
        market.source = "冻结历史 + 当日归档行情、条款、评级和公告"
        # Reuse closed signal-day data instead of backdating updates to static fields.
        past = market.panel.index.get_level_values("day")
        cached = root / "forward-pit"
        cached.mkdir(exist_ok=True)
        output = cached / (str(day) + ".parquet")
        current = market.panel.loc[past == pd.Timestamp(day)]
        if not output.exists():
            tmp = output.with_suffix(".tmp")
            current.to_parquet(tmp)
            tmp.replace(output)
        # An annual market has a full rebuilt panel already. Release its forward
        # rows before collecting a second copy from the immutable daily closes.
        market.panel = market.panel.loc[past < pd.Timestamp(start)]
        del past, current
        history = [market.panel]
        for d in market.sessions[
            (market.sessions >= pd.Timestamp(start))
            & (market.sessions <= pd.Timestamp(day))
        ]:
            path = cached / (str(d.date()) + ".parquet")
            if not path.exists():
                raise ValueError(f"缺少 {d.date()} 已封存收盘截面，应按交易日顺序补跑")
            history.append(pd.read_parquet(path, use_threads=False))
        market.panel = pd.concat(history)
        del history
        if not market.panel.index.is_monotonic_increasing:
            market.panel.sort_index(inplace=True)
        cal = pd.read_parquet(manifest.parent / "announced_calendar.parquet")
        dates = sorted(cal.loc[cal.is_open.astype(str).eq("1"), "cal_date"])
        upcoming = coupon_schedule(store.read("cb_basic", store.cut), pd.Series(dates))
        if not upcoming.empty:
            for key in ("ann_date", "pay_date", "record_date"):
                upcoming[key] = pd.to_datetime(upcoming[key])
            pending = upcoming[
                upcoming.record_date.eq(pd.Timestamp(day))
                & upcoming.pay_date.gt(pd.Timestamp(day))
            ]
            market.coupons = pd.concat(
                [market.coupons, pending], ignore_index=True
            ).drop_duplicates(["ts_code", "record_date", "pay_date"])
        return market
    finally:
        store.db.close()
