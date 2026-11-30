"""Download date-bounded, security-specific Eastmoney bond notices and reference tables."""

import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb
import pandas as pd
import requests

from quant_cb.config import load
from quant_cb.strategy import instrument_mask

ROOT = Path("data/public_notices")
NOTICES = "https://np-anotice-stock.eastmoney.com/api/security/ann"
DATA = "https://datacenter-web.eastmoney.com/api/data/v1/get"
JSL = "https://www.jisilu.cn/data/cbnew/delisted/"


def get(url, params):
    for attempt in range(3):
        try:
            response = requests.get(url, params=params, timeout=20)
            response.raise_for_status()
            return response.json()
        except (ValueError, requests.RequestException):
            if attempt == 2:
                raise
            time.sleep(2**attempt)


def write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf8")
    temp.replace(path)


def bonds():
    cfg = load()
    end = cfg.backtest.dev_end.strftime("%Y%m%d")
    start = cfg.backtest.data_start.strftime("%Y%m%d")
    with duckdb.connect("data/quant_cb.duckdb", read_only=True) as db:
        df = db.execute(
            "select * from cb_basic where list_date<=? and coalesce(delist_date,'99999999')>=?",
            [end, start],
        ).df()
    return df[instrument_mask(df, cfg.universe)].copy()


def archive_bond(job, *, root=ROOT, since_date=None):
    row, end = job
    code = row.ts_code.split(".")[0]
    since = max(str(pd.Timestamp(row.list_date).date()), since_date or "")
    path = root / "em_bonds" / end / (row.ts_code + ".json")
    if path.exists():
        return
    params = {
        "stock_list": code,
        "ann_type": "Bond",
        "begin_time": since,
        "end_time": end,
        "page_size": 100,
        "client_source": "web",
    }

    def page(n):
        j = get(NOTICES, {**params, "page_index": n})
        if j.get("success") != 1:
            raise ValueError(str(j.get("error")))
        return j["data"]

    result = page(1)
    rows = result["list"]
    count = result["total_hits"]
    for n in range(2, math.ceil(count / 100) + 1):
        rows.extend(page(n)["list"])
    if len({r["art_code"] for r in rows}) != count:
        raise ValueError(f"{code} incomplete pagination")
    for r in rows:
        if (
            code not in {c["stock_code"] for c in r["codes"]}
            or not since <= r["notice_date"][:10] <= end
        ):
            raise ValueError(f"{code} query bounds not honored")
    write(path, {"url": NOTICES, "params": params, "count": count, "items": rows})


def archive_references(end):
    fields = "SECUCODE,SECURITY_NAME_ABBR,NOTICE_DATE_SH,EXECUTE_REASON_SH,EXECUTE_PRICE_SH,RECORD_DATE_SH,EXECUTE_START_DATESH,DELIST_DATE"
    params = {
        "reportName": "RPT_BOND_CB_LIST",
        "columns": fields,
        "filter": f"(NOTICE_DATE_SH<='{end}')(EXECUTE_START_DATESH<='{end}')",
        "pageSize": 500,
        "sortColumns": "SECUCODE",
        "sortTypes": 1,
    }
    one = get(DATA, {**params, "pageNumber": 1})["result"]
    rows = one["data"]
    for n in range(2, one["pages"] + 1):
        rows.extend(get(DATA, {**params, "pageNumber": n})["result"]["data"])
    if len({r["SECUCODE"] for r in rows}) != one["count"]:
        raise ValueError("Incomplete reference table")
    write(ROOT / "em_redemptions.json", {"url": DATA, "params": params, "items": rows})
    # This endpoint has no date parameter. Retain only identification and terminal
    # facts on instruments already delisted by the end of development.
    j = get(JSL, {})
    names = ("bond_id", "bond_nm", "delist_dt", "delist_notes", "redeem_dt")
    out = [
        {k: r["cell"].get(k) for k in names}
        for r in j["rows"]
        if (r["cell"].get("delist_dt") or "9999") <= end
    ]
    write(ROOT / "jsl_dev_delist.json", {"url": JSL, "until": end, "items": out})


if __name__ == "__main__":
    cfg = load()
    end = str(cfg.backtest.dev_end)
    archive_references(end)
    rows = bonds()

    def run(row):
        try:
            archive_bond((row, end))
        except (ValueError, requests.RequestException) as exc:
            return f"{row.ts_code} {exc}"

    errors = []
    with ThreadPoolExecutor(max_workers=4) as ex:
        for i, err in enumerate(ex.map(run, rows.itertuples()), 1):
            if err:
                errors.append(err)
            if i % 100 == 0:
                print(i, "/", len(rows), flush=True)
    print("Missing requests:", errors)
    raise SystemExit(bool(errors))
