"""Archive issue terms only for bonds already listed in the development universe."""

import json
import time
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
from structured_bonds import DATA, ROOT, bonds, get, write

from quant_cb.config import load
from quant_cb.provider import Client
from quant_cb.store import Store
from quant_cb.v1_rules import ratio_from_clause

FIELDS = "ts_code,list_date,conv_start_date,conv_end_date,call_clause,par"


def main():
    end = load().backtest.dev_end.strftime("%Y%m%d")
    pool = bonds()
    directory = ROOT / "contracts" / end

    def fetch(r):
        path = directory / (r.ts_code + ".json")
        if not path.exists():
            time.sleep(1.2)
            try:
                df = Client().frame("cb_basic", {"ts_code": r.ts_code}, FIELDS)
            except ValueError as exc:
                if "频率超限" not in str(exc):
                    raise
                time.sleep(61)
                df = Client().frame("cb_basic", {"ts_code": r.ts_code}, FIELDS)
            if (
                len(df) != 1
                or df.iloc[0].ts_code != r.ts_code
                or df.iloc[0].list_date != r.list_date
            ):
                raise ValueError(f"发行资料身份不符 {r.ts_code}")
            write(path, df.iloc[0].to_dict())
        return json.loads(path.read_text(encoding="utf8"))

    with ThreadPoolExecutor(3) as workers:
        rows = list(workers.map(fetch, pool.itertuples()))
    store = Store()
    try:
        path = ROOT / "contracts_em_dev.json"
        if not path.exists():
            params = {
                "reportName": "RPT_BOND_CB_LIST",
                "columns": "SECUCODE,LISTING_DATE,TRANSFER_START_DATE,REDEEM_CLAUSE",
                "filter": f"(LISTING_DATE<='{load().backtest.dev_end}')",
                "pageSize": 500,
                "sortColumns": "SECUCODE",
                "sortTypes": 1,
            }
            first = get(DATA, {**params, "pageNumber": 1})["result"]
            items = list(first["data"])
            for n in range(2, first["pages"] + 1):
                items.extend(get(DATA, {**params, "pageNumber": n})["result"]["data"])
            if len({i["SECUCODE"] for i in items}) != first["count"]:
                raise ValueError("东财条款分页不全")
            codes = set(pool.ts_code)
            write(
                path,
                {
                    "query": params,
                    "items": [i for i in items if i["SECUCODE"] in codes],
                },
            )
        em = {
            i["SECUCODE"]: i
            for i in json.loads(path.read_text(encoding="utf8"))["items"]
        }
        cal = store.read("trade_cal", end)
        sessions = pd.Index(cal.loc[cal.is_open.eq("1"), "cal_date"].sort_values())
        checks = []
        for row in rows:
            code = row["ts_code"]
            other = em[code]
            ratio, default = ratio_from_clause(row["call_clause"])
            observed, unreadable = ratio_from_clause(other["REDEEM_CLAUSE"])
            start = str(other["TRANSFER_START_DATE"])[:10].replace("-", "")
            equivalent = sessions.searchsorted(start) == sessions.searchsorted(
                row["conv_start_date"]
            )
            if (not default and not unreadable and ratio != observed) or not equivalent:
                raise ValueError(f"{code} 赎回比例或开发期首个转股交易日冲突")
            if default and not unreadable:
                row["call_clause"] = other["REDEEM_CLAUSE"]
            checks.append(
                {
                    "ts_code": code,
                    "ts_ratio": ratio,
                    "em_ratio": observed,
                    "ts_default": default,
                    "em_default": unreadable,
                    "ts_start": row["conv_start_date"],
                    "em_start": start,
                    "same_dev_session": equivalent,
                }
            )
        pd.DataFrame(checks).to_csv(
            "reports/public_sources/v1_contract_check.csv",
            index=False,
            encoding="utf-8-sig",
        )
        store.put(
            "cb_contract",
            pd.DataFrame(rows),
            {"snapshot_until": end, "source": "Tushare cb_basic 发行条款"},
            FIELDS,
            end,
        )
    finally:
        store.db.close()
    print(f"发行条款 {len(rows)} 只")


if __name__ == "__main__":
    main()
