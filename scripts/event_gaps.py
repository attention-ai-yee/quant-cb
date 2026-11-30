"""Reconcile the development event ledger against cached filings and exit records."""

import json
import re
from datetime import datetime, time, timedelta

import duckdb
import pandas as pd
from reconcile_notices import CHINA, OUT, title_key
from structured_bonds import JSL, ROOT

from quant_cb.announcements import COLUMNS
from quant_cb.config import load


def explicit_call(title, name):
    key = title_key(title, "")
    bond = re.escape(title_key(name, ""))
    if re.search(
        "不|可能|预计|拟|意见|议案|建议|更正|补充|取消|是否|终止|暂缓|结果", key
    ):
        return False
    return bool(
        re.search(
            rf"关于(?:实施{bond}(?:提前)?赎回(?:暨摘牌)?(?:的第[一二三四五六七八九十0-9]+次)?"
            rf"(?:的)?(?:提示性|提示)?公告|提前赎回{bond}的公告|{bond}赎回(?:及摘牌)?的公告)$",
            key,
        )
    )


def read(name):
    return pd.read_csv(OUT / f"{name}.csv", dtype=str).fillna("")


def close_stop(body, name, last):
    year, month, day = int(last[:4]), int(last[4:6]), int(last[6:])
    # Require both a specific close and a definitive cessation for this bond.
    return re.search(
        rf"{year}年0?{month}月0?{day}日收市后[，,]未实施转股的[“「]?"
        + re.escape(name)
        + r"[”」]?将全部冻结[，,]停止交易",
        re.sub(r"\s+", "", body),
    )


def verified_stops(exits, gaps, dates, sessions):
    existing = pd.concat([read("partial_bond_halt"), read("akshare_bond_halt")])
    previous = dict(zip(sessions[1:], sessions[:-1]))
    rows = []
    for r in exits.itertuples():
        stop = dates.ak_stop.get(r.ts_code)
        if previous.get(stop) != r.ts_last_trade:
            continue
        if not (gaps.ts_code.eq(r.ts_code) & gaps.first_session.eq(stop)).any():
            continue
        if (
            existing.ts_code.eq(r.ts_code)
            & existing.event_date.eq(stop)
            & existing.action.eq("stop")
        ).any():
            continue
        path = ROOT / "sina_issuer_terms" / (r.ts_code + ".json")
        if not path.exists():
            continue
        for doc in json.loads(path.read_text(encoding="utf8"))["items"]:
            day = doc["date"].replace("-", "")
            match = close_stop(doc["body"], r.name, r.ts_last_trade)
            if match and day < r.ts_last_trade:
                rows.append(
                    {
                        "ts_code": r.ts_code,
                        "ann_date": day,
                        "event_date": stop,
                        "action": "stop",
                        "source_url": doc["url"],
                        "second_url": dates.em_url[r.ts_code],
                        "quote": match.group(),
                    }
                )
                break
    return pd.DataFrame(
        rows, columns=COLUMNS["bond_halt"] + ["source_url", "second_url", "quote"]
    )


def verified_calls(exits, lo, hi):
    """Rebuild a supplement relative to the two prior published batches."""
    existing = pd.concat([read("partial_cb_call"), read("akshare_cb_call")])
    existing["asof"] = existing.signal_asof.replace("", pd.NA).fillna(existing.ann_date)
    notices = read("notices")
    notices = notices[notices.status.eq("双平台同一公告")]
    eligible = {}
    for r in exits[exits.jsl_reason.eq("强赎")].itertuples():
        ledger = existing[existing.ts_code.eq(r.ts_code)]
        if (
            ledger.is_call.eq("公告实施强赎") & ledger["asof"].lt(r.ts_last_trade)
        ).any():
            continue
        for n in notices[notices.ts_code.eq(r.ts_code)].itertuples():
            day = n.ann_date.replace("-", "")
            if lo <= day < r.ts_last_trade <= hi and explicit_call(n.title, r.name):
                eligible.setdefault(n.cn_url, {})[r.ts_code] = (n, r)
    # Use the actual publication timestamp. Midnight-only labels do not
    # establish availability at that day's close.
    found = []
    for path in sorted((ROOT / "index").glob("*/*.json")):
        for cn in json.loads(path.read_text(encoding="utf8"))["items"]:
            url = "https://static.cninfo.com.cn/" + cn["path"]
            matches = eligible.pop(url, {})
            if len(matches) != 1:
                continue
            n, r = next(iter(matches.values()))
            if not explicit_call(cn["title"], r.name):
                continue
            stamp = datetime.fromtimestamp(cn["time"] / 1000, CHINA)
            if stamp.strftime("%Y-%m-%d") != n.ann_date:
                continue
            if stamp.time() == time.min or stamp.time() > time(15):
                stamp += timedelta(days=1)
            asof = stamp.strftime("%Y%m%d")
            if asof >= r.ts_last_trade:
                continue
            later = existing[existing.ts_code.eq(r.ts_code) & existing["asof"].ge(asof)]
            if later.is_call.ne("公告实施强赎").any():
                continue
            found.append(
                {
                    "ts_code": r.ts_code,
                    "ann_date": n.ann_date.replace("-", ""),
                    "signal_asof": asof,
                    "is_call": "公告实施强赎",
                    "source_url": url,
                    "second_url": n.em_url,
                    "exit_check_url": JSL,
                    "title": n.title,
                }
            )
    cols = COLUMNS["cb_call"] + [
        "signal_asof",
        "source_url",
        "second_url",
        "exit_check_url",
        "title",
    ]
    frame = pd.DataFrame(found, columns=cols).sort_values(
        ["ts_code", "signal_asof", "ann_date", "source_url"]
    )
    return frame.drop_duplicates("ts_code")


def main():
    cfg = load()
    lo, hi = (
        day.strftime("%Y%m%d")
        for day in (cfg.backtest.data_start, cfg.backtest.dev_end)
    )
    exits = read("exits")
    exits = exits[exits.ts_delist.between(lo, hi)]
    batch = verified_calls(exits, lo, hi)
    batch.to_csv(OUT / "verified_call_decisions.csv", index=False, encoding="utf-8-sig")
    with duckdb.connect("data/quant_cb.duckdb", read_only=True) as db:
        sessions = (
            db.execute(
                "select distinct cal_date from trade_cal where is_open='1' and cal_date between ? and ? order by 1",
                [lo, hi],
            )
            .df()
            .cal_date.tolist()
        )
        calls = db.execute("select * from cb_call where available_date<=?", [hi]).df()
        halts = db.execute("select * from bond_halt where event_date<=?", [hi]).df()
    rows = []
    expected = {"强赎": "公告实施强赎", "到期": "公告到期赎回"}
    for r in exits.itertuples():
        if r.jsl_reason not in expected:
            continue
        events = calls[
            calls.ts_code.eq(r.ts_code) & calls.is_call.eq(expected[r.jsl_reason])
        ]
        events = events[events.available_date.le(r.ts_delist)]
        rows.append(
            {
                "ts_code": r.ts_code,
                "name": r.name,
                "reason": r.jsl_reason,
                "last_trade": r.ts_last_trade,
                "first_known": events.available_date.min(),
                "known_before_last_trade": events.available_date.lt(
                    r.ts_last_trade
                ).any(),
                "payment_date_known": events.call_date.notna().any(),
                "net_price_known": events.call_price_tax.notna().any(),
            }
        )
    decisions = pd.DataFrame(rows)
    decisions.to_csv(OUT / "call_review.csv", index=False, encoding="utf-8-sig")
    gaps = read("no_trade_intervals")
    dates = read("akshare_dates").set_index("ts_code")
    stops = verified_stops(exits, gaps, dates, sessions)
    stops.to_csv(OUT / "verified_close_stops.csv", index=False, encoding="utf-8-sig")
    last = exits.set_index("ts_code").ts_last_trade
    starts = set(
        halts.loc[
            halts.action.isin(["stop", "suspend"]), ["ts_code", "event_date"]
        ].itertuples(index=False, name=None)
    )
    gaps["start_in_ledger"] = [
        (r.ts_code, r.first_session) in starts for r in gaps.itertuples()
    ]
    gaps["ak_stop"] = gaps.ts_code.map(dates.ak_stop)
    gaps["post_final_trade"] = gaps.first_session.gt(
        gaps.ts_code.map(last).fillna("99999999")
    )
    gaps["structural_stop_match"] = gaps.post_final_trade & gaps.first_session.eq(
        gaps.ak_stop
    )
    gaps.to_csv(OUT / "halt_review.csv", index=False, encoding="utf-8-sig")
    pending = gaps[~gaps.start_in_ledger]
    print(f"Supplements: {len(batch)} call decisions, {len(stops)} trading stops")
    print(decisions.groupby("reason").known_before_last_trade.agg(["sum", "count"]))
    print(
        f"Unmatched gap starts: {len(pending)}, matching structured exit stop: {pending.structural_stop_match.sum()}"
    )


if __name__ == "__main__":
    main()
