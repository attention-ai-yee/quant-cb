"""Reconcile execution-day gaps and known intraday call disclosure timestamps."""

import json
from urllib.parse import parse_qs, urlsplit

import akshare as ak
import pandas as pd
from akshare_history import CACHE, REPORT
from structured_bonds import ROOT, get, write

from quant_cb.config import load
from quant_cb.store import Store


def corrected_quote(code, day):
    ident = code[-2:].lower() + code[:6]
    path = ROOT / "verified_bars" / f"{code}_{day}.json"
    saved = json.loads(path.read_text(encoding="utf8")) if path.exists() else None
    if saved:
        r = pd.Series(saved["sina"])
    else:
        data = ak.bond_cb_daily_sina(ident)
        obs = data[pd.to_datetime(data.date).dt.strftime("%Y%m%d").eq(day)]
        if len(obs) != 1:
            raise ValueError(f"新浪行情不唯一 {code} {day}")
        r = obs.iloc[0]
    # Query the historical interval only. The precision of the Shenzhen amount
    # follows Sohu's published thousands-of-yuan decimal in 10,000 CNY units.
    if ident.startswith("sh"):
        url = "https://yunhq.sse.com.cn:32042/v1/sh1/dayk/" + code[:6]
        source = (
            saved["response"]
            if saved
            else get(
                url,
                {
                    "select": "date,open,high,low,close,volume,amount",
                    "begin": day,
                    "end": day,
                },
            )
        )
        [v] = source["kline"]
        if (
            str(v[0]) != day
            or source["code"] != code[:6]
            or list(r[["open", "high", "low", "close"]]) != v[1:5]
            or v[5] * 10 != r.volume
        ):
            raise ValueError(f"交易所与新浪冲突 {code}")
        amount = v[6] / 10000
    else:
        url = "https://q.stock.sohu.com/hisHq"
        source = (
            saved["response"]
            if saved
            else get(
                url,
                {
                    "code": "cn_" + code[:6],
                    "start": (pd.Timestamp(day) - pd.DateOffset(days=2)).strftime(
                        "%Y%m%d"
                    ),
                    "end": min(
                        (pd.Timestamp(day) + pd.DateOffset(days=2)).date(),
                        load().backtest.dev_end,
                    ).strftime("%Y%m%d"),
                    "stat": 1,
                    "order": "D",
                    "period": "d",
                    "rt": "json",
                },
            )
        )
        [v] = [v for v in source[0]["hq"] if v[0].replace("-", "") == day]
        if (
            any(
                abs(float(v[i]) - r[k]) > 0.0051
                for i, k in [(1, "open"), (2, "close"), (5, "low"), (6, "high")]
            )
            or abs(float(v[7]) * 100 - r.volume) > 50
        ):
            raise ValueError(f"搜狐与新浪冲突 {code}")
        amount = float(v[8])
    if not r.low <= amount * 10000 / r.volume <= r.high:
        raise ValueError("成交额单位不一致")
    write(
        ROOT / "verified_bars" / f"{code}_{day}.json",
        {
            "source": url,
            "response": source,
            "sina": {
                k: float(r[k]) for k in ("open", "high", "low", "close", "volume")
            },
        },
    )
    return {
        "ts_code": code,
        "trade_date": day,
        **{k: r[k] for k in ("open", "high", "low", "close")},
        "vol": r.volume / 10,
        "amount": amount,
    }


def main():
    cfg = load()
    hi = cfg.backtest.dev_end.strftime("%Y%m%d")
    gaps = pd.read_csv(REPORT / "halt_review.csv", dtype=str)
    store = Store()
    try:
        cal = store.read("trade_cal", hi)
        sessions = cal.loc[cal.is_open.eq("1"), "cal_date"]
        rows, fixes = [], []
        for r in gaps.itertuples():
            if r.start_in_ledger == "True":
                continue
            days = sessions[sessions.between(r.first_session, r.last_session)]
            if len(days) != int(r.sessions):
                raise ValueError("区间与交易日历不一致")
            matched = r.structural_stop_match == "True"
            if not matched:
                path = (
                    CACHE
                    / "quotes"
                    / f"{r.ts_code}_{cfg.backtest.data_start:%Y%m%d}_{hi}.json"
                )
                data = json.loads(path.read_text(encoding="utf8"))
                quote = {q["day"]: q["volume"] for q in data["items"]}
                if not quote or len(quote) != len(data["items"]):
                    raise ValueError("缺少有效新浪日线")
            for day in days:
                kind = "structured_stop" if matched else "two_sources_no_trade"
                if not matched and quote.get(day, 0) > 0:
                    fixes.append(corrected_quote(r.ts_code, day))
                    kind = "restored_trade"
                rows.append(
                    {
                        "ts_code": r.ts_code,
                        "trade_date": day,
                        "kind": kind,
                        "first_session": r.first_session,
                    }
                )
        for table, records in (("cb_daily_fix", fixes), ("cb_session_check", rows)):
            store.put(
                table,
                pd.DataFrame(records),
                {"dev_until": hi, "source": "AKShare 新浪日线与原始成交记录核对"},
                "",
                hi,
            )
        df = pd.DataFrame(rows)
        df.to_csv(REPORT / "v1_sessions.csv", index=False, encoding="utf-8-sig")
        print(df.groupby("kind").size())
        times = {}
        for path in (ROOT / "index").glob("*/*.json"):
            for item in json.loads(path.read_text(encoding="utf8"))["items"]:
                times["https://static.cninfo.com.cn/" + item["path"]] = item["time"]
        known = []
        batch = pd.concat(
            [
                pd.read_csv(REPORT / (name + ".csv"), dtype=str)
                for name in (
                    "akshare_cb_call",
                    "partial_cb_call",
                    "verified_call_decisions",
                )
            ]
        ).fillna("")
        for r in batch.itertuples():
            params = parse_qs(urlsplit(r.source_url).query)
            stamp = params.get("announcementTime", [""])[0]
            if not stamp:
                ms = times.get(r.source_url) or times.get(r.second_url)
                if ms:
                    stamp = str(
                        pd.Timestamp(ms, unit="ms", tz="UTC")
                        .tz_convert("Asia/Shanghai")
                        .tz_localize(None)
                    )
            if (
                stamp
                and pd.Timestamp(stamp).time() != pd.Timestamp(stamp).normalize().time()
            ):
                known.append(
                    {
                        "ts_code": r.ts_code,
                        "ann_date": r.ann_date,
                        "is_call": r.is_call,
                        "published_at": stamp,
                    }
                )
        if known:
            clock = (
                pd.DataFrame(known)
                .sort_values("published_at")
                .drop_duplicates(["ts_code", "ann_date", "is_call"], keep="last")
            )
            store.put(
                "cb_disclosure_clock",
                clock,
                {"dev_until": hi, "source": "AKShare 与巨潮披露时分"},
                "",
                hi,
            )
    finally:
        store.db.close()


if __name__ == "__main__":
    main()
