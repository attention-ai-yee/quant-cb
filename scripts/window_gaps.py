"""Reconcile no-trade days in the audit window, without generating signals."""

import json
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path

import akshare as ak
import duckdb
import pandas as pd
import requests
from structured_bonds import DATA, get, write
from window_sources import CACHE, END, HI, LO, ROOT, START, cohort

DOCS = Path("docs/presign")


def load_url(url, params):
    response = requests.get(url, params=params, timeout=20)
    response.raise_for_status()
    return response.json(), response.url


def verify_bar(code, day, issuer, db):
    path = CACHE / "repair" / f"{code}_{day}.json"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf8"))
    symbol, market = code.split(".")
    ident = market.lower() + symbol
    date = pd.Timestamp(day).date().isoformat()
    [sina] = [
        row
        for row in json.loads(
            (CACHE / "sina" / (code + ".json")).read_text(encoding="utf8")
        )
        if row["day"] == day
    ]
    data, tx_url = load_url(
        "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
        {"param": f"{ident},day,{date},{date},10,"},
    )
    [bar] = data["data"][ident]["day"]
    cols = ("open", "close", "high", "low")
    ohlc = [sina[key] for key in cols]
    lots = sina["volume"] / 10
    if (
        bar[0] != date
        or [float(v) for v in bar[1:5]] != ohlc
        or abs(float(bar[5]) - lots) > 0.5
    ):
        raise ValueError(f"{code} 腾讯和新浪日线不符")
    pre_close = None
    if market == "SH":
        data, url = load_url(
            "https://yunhq.sse.com.cn:32042/v1/sh1/dayk/" + symbol,
            {
                "select": "date,open,close,high,low,volume,amount",
                "begin": day,
                "end": day,
            },
        )
        [ex] = data["kline"]
        if (
            data["code"] != symbol
            or str(ex[0]) != day
            or ex[1:5] != ohlc
            or ex[5] != lots
        ):
            raise ValueError(f"{code} 与上交所行情冲突")
        amount = ex[6] / 10000
    else:
        data, url = load_url(
            "https://www.szse.cn/api/report/ShowReport/data",
            {
                "CATALOGID": "1815_stock_bond",
                "SHOWTYPE": "JSON",
                "TABKEY": "tab1",
                "txtDMorJC": symbol,
                "txtBeginDate": date,
                "txtEndDate": date,
            },
        )
        [ex] = data[0]["data"]
        if (
            ex["zqdm"] != symbol
            or ex["jyrq"] != date
            or [float(ex[k]) for k in ("ks", "ss", "zg", "zd")] != ohlc
        ):
            raise ValueError(f"{code} 与深交所行情冲突")
        if "万元" not in data[0]["metadata"]["cols"]["cjje"]:
            raise ValueError("深交所披露单位变化")
        pre_close = float(ex["qss"])
        amount = float(ex["cjje"].replace(",", ""))
    if not sina["low"] <= amount * 10000 / sina["volume"] <= sina["high"]:
        raise ValueError(f"{code} 成交单位核算不符")
    data, valuation_url = load_url(
        DATA,
        {
            "reportName": "RPTA_WEB_KZZ_LS",
            "columns": "DATE,ZCODE,FCLOSE,SWAPVALUE,SWAPOR",
            "filter": f"""(ZCODE="{symbol}")(DATE='{date}')""",
        },
    )
    [valuation] = data["result"]["data"]
    ref_date, conversion = db.execute(
        """select publish_date,convert_price from read_parquet(?)
        where ts_code=? and publish_date<=? and end_date<=? and convert_price>0
        order by end_date desc,publish_date desc limit 1""",
        [str(ROOT / "raw/cb_share/*.parquet"), code, day, day],
    ).fetchone()
    stock = db.execute(
        "select close from read_parquet(?) where ts_code=? and trade_date=?",
        [str(ROOT / "raw/daily/*.parquet"), issuer, day],
    ).fetchone()
    if stock:
        stock_close = stock[0]
    else:
        from quant_cb.provider import Client

        (row,) = (
            Client()
            .frame(
                "daily",
                {"ts_code": issuer, "trade_date": day},
                "ts_code,trade_date,close",
            )
            .to_dict("records")
        )
        if (row["ts_code"], row["trade_date"]) != (issuer, day):
            raise ValueError("正股代码或日期不符")
        stock_close = row["close"]
    parity = 100 * stock_close / conversion
    premium = (sina["close"] / parity - 1) * 100
    if (valuation["DATE"][:10], valuation["ZCODE"], valuation["FCLOSE"]) != (
        date,
        symbol,
        sina["close"],
    ) or (
        abs(parity - valuation["SWAPVALUE"]) > 1e-6
        or abs(premium - valuation["SWAPOR"]) > 1e-6
    ):
        raise ValueError(f"{code} 双源转股价值或溢价不符")
    record = dict(
        ts_code=code,
        trade_date=day,
        pre_close=pre_close,
        **{k: sina[k] for k in cols},
        vol=lots,
        amount=amount,
        bond_value=None,
        bond_over_rate=None,
        cb_value=parity,
        cb_over_rate=premium,
    )
    evidence = {
        "record": record,
        "exchange_url": url,
        "exchange_record": ex,
        "tencent_url": tx_url,
        "tencent_day": bar,
        "sina_url": f"https://finance.sina.com.cn/realstock/company/{ident}/hisdata/klc_kl.js",
        "sina_volume_bonds": sina["volume"],
        "valuation_url": valuation_url,
        "valuation": valuation,
        "conversion_published": ref_date,
        "conversion_price": conversion,
        "stock_code": issuer,
        "stock_close": stock_close,
    }
    write(path, evidence)
    return evidence


def import_gaps(store):
    if store.root.resolve() != ROOT.resolve():
        raise ValueError("停牌核对只导入独立数据审计库")
    paths = {
        "cb_session_check": DOCS / "window_gaps.csv",
        "cb_daily_supplement": DOCS / "window_gap_bars.csv",
    }
    for name, path in paths.items():
        data = pd.read_csv(
            path, dtype={"ts_code": str, "trade_date": str, "first_session": str}
        )
        if (
            name == "cb_session_check"
            and not data.kind.isin(
                ["structured_stop", "two_sources_no_trade", "restored_trade"]
            ).all()
        ):
            raise ValueError("有未核实的行情缺口")
        if (
            not data.trade_date.between(LO, HI).all()
            or data.duplicated(["ts_code", "trade_date"]).any()
        ):
            raise ValueError("券日重复或在授权窗口外")
        store.put(
            name,
            data,
            {
                "source": "独立数据审计行情核对",
                "sha256": sha256(path.read_bytes()).hexdigest(),
            },
            "",
            HI,
        )


def main():
    pool = cohort()
    db = duckdb.connect()
    db.register("pool", pool)
    bars = str(ROOT / "raw/cb_daily/*.parquet")
    cal = str(ROOT / "raw/trade_cal/*.parquet")
    gaps = db.execute(
        """
        with dates as (select distinct cal_date from read_parquet(?) where is_open='1'
                       and cal_date between ? and ?),
        bars as (select ts_code, trade_date, vol from read_parquet(?))
        select p.ts_code, cal_date from pool p join dates on cal_date between list_date
        and coalesce(delist_date,'99999999') left join bars on bars.ts_code=p.ts_code
        and trade_date=cal_date where coalesce(vol,0)=0 order by p.ts_code, cal_date
        """,
        [cal, LO, HI, bars],
    ).df()
    actual = dict(
        db.execute(
            "select ts_code,max(trade_date) from read_parquet(?) where vol>0 group by ts_code",
            [bars],
        ).fetchall()
    )
    calendar = sorted(
        r[0]
        for r in db.execute(
            "select distinct cal_date from read_parquet(?) where is_open='1' and cal_date between ? and ?",
            [cal, LO, HI],
        ).fetchall()
    )
    observed = {
        r[0]
        for r in db.execute(
            "select distinct trade_date from read_parquet(?)", [bars]
        ).fetchall()
    }
    if set(calendar) != observed:
        raise ValueError("全区间转债日线请求尚未齐备")
    with duckdb.connect("data/quant_cb.duckdb", read_only=True) as dev:
        finals = dev.execute(
            "select ts_code,max(trade_date) from cb_daily where vol>0 and trade_date<? group by ts_code",
            [LO],
        ).fetchall()
        previous = [
            r[0]
            for r in dev.execute(
                "select distinct cal_date from trade_cal where is_open='1' and cal_date<? order by cal_date",
                [LO],
            ).fetchall()
        ]
        carried = set(
            dev.execute(
                "select ts_code,event_date from bond_halt where action='stop' and event_date<?",
                [LO],
            ).fetchall()
        )
    for code, day in finals:
        actual[code] = max(day, actual.get(code, ""))
    all_sessions = pd.Index(previous + calendar)
    params = {
        "reportName": "RPT_CB_IMPORTANTDATE",
        "columns": "SECUCODE,DATE_TYPE,START_DATE",
        "filter": f"""(DATE_TYPE="停止交易日")(START_DATE>='{START}')(START_DATE<='{END}')""",
        "sortColumns": "SECUCODE,START_DATE",
        "sortTypes": "1,1",
        "pageSize": 500,
    }
    first = get(DATA, params)["result"]
    stops = list(first["data"])
    for n in range(2, first["pages"] + 1):
        stops.extend(get(DATA, {**params, "pageNumber": n})["result"]["data"])
    if len(stops) != first["count"]:
        raise ValueError("停止交易日数据分页不全")
    stop = {(r["SECUCODE"], r["START_DATE"][:10].replace("-", "")) for r in stops}
    write(CACHE / "em_stops.json", {"query": params, "rows": stops})
    stop.update(carried)
    outcomes = {
        r["SECUCODE"]: str(r["DELIST_DATE"])[:10].replace("-", "")
        for r in json.loads((CACHE / "em_terms.json").read_text(encoding="utf8"))
    }
    delisted = dict(zip(pool.ts_code, pool.delist_date))

    def by_bond(item):
        code, frame = item
        days = list(frame.cal_date)
        final = actual.get(code, "")
        next_index = all_sessions.searchsorted(final, side="right")
        terminal = None
        if final in all_sessions and next_index < len(all_sessions):
            next_session = all_sessions[next_index]
            if (code, next_session) in stop:
                terminal = next_session
        other = [d for d in days if terminal is None or d < terminal]
        rows = [[code, d, "structured_stop", terminal] for d in days if d not in other]
        if not other:
            return rows
        path = CACHE / "sina" / (code + ".json")
        if not path.exists():
            history = ak.bond_cb_daily_sina(code[-2:].lower() + code[:6])
            history["day"] = pd.to_datetime(history.date).dt.strftime("%Y%m%d")
            data = history[history.day.le(HI) & history.volume.gt(0)]
            if data.empty or data.day.duplicated().any():
                raise ValueError(f"{code} 新浪日线为空或重复")
            write(
                path,
                data[["day", "open", "high", "low", "close", "volume"]].to_dict(
                    "records"
                ),
            )
        quote = {r["day"]: r for r in json.loads(path.read_text(encoding="utf8"))}
        first, last = min(quote), max(quote)
        closed = (
            pd.notna(delisted[code])
            and delisted[code] == outcomes.get(code)
            and last == final
        )
        for d in other:
            kind = "unverified"
            if d in quote:
                kind = "source_has_trade"
            elif first <= d <= last or (closed and first <= d <= delisted[code]):
                kind = "two_sources_no_trade"
            rows.append([code, d, kind, d])
        return rows

    rows = []
    with ThreadPoolExecutor(3) as ex:
        for group in ex.map(by_bond, gaps.groupby("ts_code")):
            rows.extend(group)
    out = pd.DataFrame(rows, columns=["ts_code", "trade_date", "kind", "first_session"])
    out = out.sort_values(["ts_code", "trade_date"])
    # A segment starts after a session with a trade or a change in evidence.
    pos = out.trade_date.map(dict(zip(calendar, range(len(calendar)))))
    split = (
        out.ts_code.ne(out.ts_code.shift())
        | out.kind.ne(out.kind.shift())
        | pos.diff().ne(1)
    )
    segments = out.groupby(split.cumsum()).trade_date.transform("first")
    open_gaps = out.kind.ne("structured_stop")
    out.loc[open_gaps, "first_session"] = segments[open_gaps]
    DOCS.mkdir(parents=True, exist_ok=True)
    verified = []
    for r in out.loc[out.kind.eq("source_has_trade")].itertuples():
        issuer = pool.loc[pool.ts_code.eq(r.ts_code), "stk_code"].item()
        verified.append(verify_bar(r.ts_code, r.trade_date, issuer, db))
    if verified:
        pd.DataFrame([e["record"] for e in verified]).to_csv(
            DOCS / "window_gap_bars.csv", index=False
        )
        (DOCS / "window_gap_quotes.json").write_text(
            json.dumps(verified, ensure_ascii=False, indent=2) + "\n", encoding="utf8"
        )
        out.loc[out.kind.eq("source_has_trade"), "kind"] = "restored_trade"
    out.to_csv(CACHE / "gap_check.csv", index=False)
    out.to_csv(DOCS / "window_gaps.csv", index=False)
    print(out.kind.value_counts())


if __name__ == "__main__":
    main()
