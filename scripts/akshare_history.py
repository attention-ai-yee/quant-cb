"""Fetch development-period field evidence via AKShare. Run from the repo root."""

import argparse
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import akshare as ak
import pandas as pd
import requests
from structured_bonds import ROOT, bonds, write

from quant_cb.config import load

CACHE = ROOT / "akshare_dev"
REPORT = Path("reports/public_sources")
WORDS = ("提前赎回", "赎回条件", "到期兑付", "赎回实施")


def fetch(job):
    kind, symbol, since, until = job
    path = CACHE / kind / f"{symbol}_{since}_{until}.json"
    if path.exists():
        return
    if kind == "issuer":
        frame = ak.stock_individual_notice_report(
            symbol=symbol,
            indicator="全部",
            start_date=str(pd.Timestamp(since).date()),
            end_date=str(pd.Timestamp(until).date()),
        )
        rows = []
        for r in frame.to_dict("records"):
            day = str(r["公告日期"]).replace("-", "")
            if not since <= day <= until:
                raise ValueError("公告日期越界")
            if str(r["代码"]) == symbol and re.search("赎回|兑付", r["公告标题"]):
                rows.append(
                    {
                        "day": day,
                        "issuer": symbol,
                        "title": r["公告标题"],
                        "url": r["网址"],
                    }
                )
    elif kind == "disclosure":
        frame = ak.stock_zh_a_disclosure_report_cninfo(
            symbol="", keyword=symbol, start_date=since, end_date=until
        )
        rows = []
        for r in frame.to_dict("records"):
            day = str(r["公告时间"])[:10].replace("-", "")
            if not since <= day <= until:
                raise ValueError("披露日期越界")
            rows.append(
                {
                    "day": day,
                    "issuer": str(r["代码"]),
                    "title": re.sub("<[^>]+>", "", r["公告标题"]),
                    "url": r["公告链接"].replace("http://", "https://", 1),
                }
            )
    elif kind == "terms":
        info = getattr(ak, "bond_cb_info_em", None) or ak.bond_zh_cov_info
        frame = info(symbol[:6], "基本信息")
        if set(frame.SECUCODE) != {symbol}:
            raise ValueError("证券不匹配")
        rows = []
        for r in frame.itertuples():
            day = str(r.NOTICE_DATE_SH)[:10].replace("-", "")
            if since <= day <= until and pd.notna(r.EXECUTE_PRICE_SH):
                rows.append({"day": day, "price": float(r.EXECUTE_PRICE_SH)})
    elif kind == "dates":
        info = getattr(ak, "bond_cb_info_em", None) or ak.bond_zh_cov_info
        frame = info(symbol[:6], "重要日期")
        if set(frame.SECUCODE) != {symbol}:
            raise ValueError("证券不匹配")
        rows = [
            {"field": r.DATE_TYPE, "day": str(r.START_DATE)[:10].replace("-", "")}
            for r in frame.itertuples()
            if re.search("赎回|停止交易|摘牌|退市|兑付", r.DATE_TYPE)
            and since <= str(r.START_DATE)[:10].replace("-", "") <= until
        ]
    elif kind == "quotes":
        history = getattr(ak, "bond_cb_daily_sina", None) or ak.bond_zh_hs_cov_daily
        frame = history(symbol[-2:].lower() + symbol[:6])
        dates = pd.to_datetime(frame.date).dt.strftime("%Y%m%d")
        selected = dates.between(since, until)
        rows = pd.DataFrame(
            {
                "day": dates[selected],
                "volume": pd.to_numeric(frame.loc[selected, "volume"]),
            }
        ).to_dict("records")
    else:
        identifier = symbol[-2:].lower() + symbol[:6]
        frame = ak.bond_cb_profile_sina(identifier)
        data = dict(zip(frame.item, frame.value))
        if str(data.get("债券代码")).lower() != identifier:
            raise ValueError("证券不匹配")
        rows = [
            {"field": k, "day": str(data[k]).replace("-", "")}
            for k in ("兑付日", "摘牌日")
            if k in data and since <= str(data[k]).replace("-", "") <= until
        ]
    write(path, {"akshare": ak.__version__, "query": job, "items": rows})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--quotes-only", action="store_true")
    parser.add_argument("--terms-only", action="store_true")
    parser.add_argument("--issuer-only", action="store_true")
    parser.add_argument("--gap-quotes", action="store_true")
    args = parser.parse_args()
    cfg = load()
    since = pd.Timestamp(cfg.backtest.data_start)
    end = pd.Timestamp(cfg.backtest.dev_end)
    exits = pd.read_csv(REPORT / "exits.csv", dtype=str)
    jobs = []
    for bond in exits.ts_code:
        jobs.extend(
            (kind, bond, since.strftime("%Y%m%d"), end.strftime("%Y%m%d"))
            for kind in ("dates", "profile", "terms")
        )
    for month in pd.period_range(since, end, freq="M"):
        a, b = max(month.start_time, since), min(month.end_time, end)
        jobs.extend(
            ("disclosure", word, a.strftime("%Y%m%d"), b.strftime("%Y%m%d"))
            for word in WORDS
        )
    if args.quotes_only:
        jobs = []
    halts = pd.read_csv(REPORT / "halt_checks.csv", dtype=str)
    baseline = pd.read_csv(REPORT / "partial_bond_halt.csv", dtype=str)
    prior = set(zip(baseline.ts_code, baseline.event_date, baseline.action))
    missing = {
        r.ts_code
        for r in halts.itertuples()
        if r.action == "resume" and (r.ts_code, r.event_date, r.action) not in prior
    }
    jobs.extend(
        ("quotes", code, since.strftime("%Y%m%d"), end.strftime("%Y%m%d"))
        for code in sorted(missing)
    )

    if args.terms_only:
        jobs = [job for job in jobs if job[0] == "terms"]
    if args.gap_quotes:
        gaps = pd.read_csv(REPORT / "halt_review.csv")
        codes = gaps.loc[~gaps.start_in_ledger & ~gaps.structural_stop_match, "ts_code"]
        jobs = [
            ("quotes", code, since.strftime("%Y%m%d"), end.strftime("%Y%m%d"))
            for code in sorted(set(codes))
        ]
    if args.issuer_only:
        from urllib.parse import parse_qs, urlsplit

        from akshare_fill import announcement_id, archived, status

        known = {
            parse_qs(urlsplit(r["url"]).query)["announcementId"][0]
            for _, r in archived("disclosure")
        }
        notices = pd.read_csv(REPORT / "notices.csv", dtype=str).fillna("")
        selected = notices[
            (notices.status == "双平台同一公告")
            & notices.ann_date.between(str(since.date()), str(end.date()))
            & ~notices.cn_url.map(announcement_id).isin(known)
        ].copy()
        selected = selected[
            selected.apply(lambda r: bool(status(r.title, r["columns"])), axis=1)
        ]
        selected["issuer"] = selected.ts_code.map(
            bonds().set_index("ts_code").stk_code.str[:6]
        )
        jobs = [
            (
                "issuer",
                issuer,
                g.ann_date.min().replace("-", ""),
                g.ann_date.max().replace("-", ""),
            )
            for (issuer, _), g in selected.groupby(
                ["issuer", selected.ann_date.str[:4]]
            )
        ]

    def run(job):
        for attempt in range(2):
            try:
                fetch(job)
                return
            except (
                requests.RequestException,
                ValueError,
                KeyError,
                IndexError,
                TypeError,
            ) as exc:
                if attempt:
                    return {"query": job, "error": str(exc)[:240]}
                time.sleep(0.4)

    with ThreadPoolExecutor(3) as pool:
        failures = [result for result in pool.map(run, jobs) if result]
    write(
        CACHE
        / (
            "gap_quotes_retrieval.json"
            if args.gap_quotes
            else "issuer_retrieval.json"
            if args.issuer_only
            else (
                "terms_retrieval.json"
                if args.terms_only
                else "quote_retrieval.json"
                if args.quotes_only
                else "retrieval.json"
            )
        ),
        {"jobs": len(jobs), "failures": failures, "akshare": ak.__version__},
    )
    print(f"requests={len(jobs)} unresolved={len(failures)}")


if __name__ == "__main__":
    main()
