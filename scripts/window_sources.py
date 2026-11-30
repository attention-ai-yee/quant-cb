"""Collect dated reference data for the independent data audit."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pandas as pd
from public_notices import collect
from structured_bonds import DATA, JSL, archive_bond, get, write

from quant_cb.config import load
from quant_cb.provider import Client
from quant_cb.strategy import instrument_mask

ROOT = Path("data/window_audit")
CACHE = ROOT / "evidence"
PERIOD = load().backtest
START, END = str(PERIOD.holdout_start), str(PERIOD.holdout_end)
LO, HI = START.replace("-", ""), END.replace("-", "")
FIELDS = "ts_code,list_date,conv_start_date,conv_end_date,call_clause,par"


def cohort():
    [file] = (ROOT / "raw/cb_basic").glob("*.parquet")
    basic = pd.read_parquet(file)
    return basic[
        instrument_mask(basic, load().universe)
        & basic.list_date.le(HI)
        & (basic.delist_date.isna() | basic.delist_date.ge(LO))
    ]


def fetch_reference():
    params = {
        "reportName": "RPT_BOND_CB_LIST",
        "columns": "SECUCODE,SECURITY_NAME_ABBR,LISTING_DATE,TRANSFER_START_DATE,REDEEM_CLAUSE,NOTICE_DATE_SH,RECORD_DATE_SH,EXECUTE_START_DATESH,EXECUTE_REASON_SH,DELIST_DATE",
        "filter": f"(LISTING_DATE<='{END}')",
        "pageSize": 500,
        "sortColumns": "SECUCODE",
        "sortTypes": 1,
    }
    first = get(DATA, {**params, "pageNumber": 1})["result"]
    rows = list(first["data"])
    for i in range(2, first["pages"] + 1):
        rows.extend(get(DATA, {**params, "pageNumber": i})["result"]["data"])
    if len({r["SECUCODE"] for r in rows}) != first["count"]:
        raise ValueError("东方财富条款分页不全")
    ids = set(cohort().ts_code)
    write(CACHE / "em_terms.json", [r for r in rows if r["SECUCODE"] in ids])
    terms = Client().frame("cb_basic", {}, FIELDS)
    write(CACHE / "ts_terms.json", terms[terms.ts_code.isin(ids)].to_dict("records"))
    jsl = [r["cell"] for r in get(JSL, {})["rows"]]
    write(
        CACHE / "jsl_exits.json",
        [
            {k: r.get(k) for k in ("bond_id", "delist_dt", "redeem_dt", "delist_notes")}
            for r in jsl
            if START <= (r.get("delist_dt") or "") <= END
        ],
    )


def fetch(job):
    kind, item = job
    try:
        if kind == "em":
            archive_bond((item, END), root=CACHE, since_date=START)
        else:
            first = max(PERIOD.holdout_start, item.start_time.date())
            last = min(PERIOD.holdout_end, item.end_time.date())
            path = CACHE / "cn" / f"{item}.json"
            if not path.exists():
                write(path, collect("redemption", first, last))
    except (ValueError, OSError, KeyError, TypeError) as exc:
        return {
            "query": str(item if kind == "cn" else item.ts_code),
            "error": str(exc)[:200],
        }


def main():
    fetch_reference()
    jobs = [("cn", month) for month in pd.period_range(START, END, freq="M")]
    jobs += [("em", row) for row in cohort().itertuples()]
    with ThreadPoolExecutor(5) as workers:
        errors = [err for err in workers.map(fetch, jobs) if err]
    write(CACHE / "errors.json", errors)
    print(f"{len(jobs)} requests, {len(errors)} failed")


if __name__ == "__main__":
    main()
