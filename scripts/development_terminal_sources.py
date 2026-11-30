"""Collect development-period closing notices without opening the frozen development database."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb
import pandas as pd
from structured_bonds import archive_bond
from window_terminal_secondary import download, org_ids
from window_terminal_sources import ARCHIVE, SNAP, fetch

from quant_cb.config import load
from quant_cb.strategy import instrument_mask

CONFIG = load()
BEGIN = str(CONFIG.backtest.dev_start)
END = str(CONFIG.backtest.dev_end)
LO, HI = BEGIN.replace("-", ""), END.replace("-", "")
EM = Path("data/public_notices/em_bonds") / END
TARGET = ARCHIVE / "dev_bonds"


def inventory():
    with duckdb.connect(str(SNAP), read_only=True) as db:
        df = db.execute(
            """with bars as(
            select ts_code,trade_date,vol,0 priority from cb_daily
            union all select ts_code,trade_date,vol,1 from cb_daily_supplement
            union all select ts_code,trade_date,vol,2 from cb_daily_fix),
            effective as(select * from bars where trade_date<=? qualify row_number() over
              (partition by ts_code,trade_date order by priority desc)=1),
            by_bond as(select ts_code, max(trade_date) as last_bar, max(trade_date) filter(where vol>0) as last_trade,
              count(*) filter(where trade_date>=?) as window_rows,
              count(*) filter(where trade_date>=? and vol>0) as active_sessions from effective group by ts_code)
            select b.*,q.last_bar,q.last_trade,q.window_rows,q.active_sessions from by_bond q
            join cb_basic b using(ts_code) where q.window_rows>0 and coalesce(q.last_trade,'')<? order by b.ts_code""",
            [HI, LO, LO, HI],
        ).df()
    df["delist_date"] = df.delist_date.where(df.delist_date.le(HI))
    df["v1"] = instrument_mask(df, CONFIG.universe)
    return df


def select(row):
    path = EM / (row.ts_code + ".json")
    if not path.exists():
        archive_bond((row, END), root=TARGET, since_date=BEGIN)
        path = TARGET / "em_bonds" / END / path.name
    queue = {}
    for r in json.loads(path.read_text(encoding="utf8"))["items"]:
        title, day = r["title"], r["notice_date"][:10]
        if day > END or day < str(CONFIG.backtest.data_start):
            continue
        if re.search(
            "不提前|不行使|不赎回|理财|律师|意见|核查|预计|议案|可能|结构性存款|行权|回售",
            title,
        ):
            continue
        if not re.search(
            "赎回|到期兑付|摘牌|本息兑付|清偿|终止上市|停止交易|无法兑付", title
        ):
            continue
        art = r["art_code"]
        queue[art] = {
            "code": row.ts_code,
            "name": row.bond_short_name,
            "issuer": str(row.stk_code)[:6],
            "day": day,
            "title": title,
            "art": art,
        }
    docs = sorted(queue.values(), key=lambda r: (r["day"], r["art"]))
    named = [r for r in docs if row.bond_short_name in r["title"]]
    # Multiple issues can share an issuer's feed. Prefer this security's title.
    chosen = []
    refs = pd.read_csv("reports/public_sources/redemption_terms.csv", dtype=str)
    dated = refs[refs.ts_code.eq(row.ts_code)].ann_date.to_list()
    chosen.extend(r for r in docs if r["day"] in dated and "赎回" in r["title"])
    attention = {
        "113020.SH",
        "113515.SH",
        "113559.SH",
        "123009.SZ",
        "110031.SH",
        "113009.SH",
        "123055.SZ",
        "128029.SZ",
        "128102.SZ",
        "128113.SZ",
        "113034.SH",
        "113556.SH",
        "123003.SZ",
        "123008.SZ",
        "123016.SZ",
        "123019.SZ",
        "123026.SZ",
        "123032.SZ",
        "123041.SZ",
        "128038.SZ",
        "128068.SZ",
    }
    if row.ts_code in attention:
        for pattern in ("摘牌", "第一次|首次", "实施|到期赎回", "结果"):
            portion = [r for r in docs if re.search(pattern, r["title"])]
            if portion:
                chosen.extend([portion[0], portion[-1]])
    if row.ts_code == "128012.SZ":
        chosen += [
            r
            for r in docs
            if r["day"] == "2021-03-20" or r["day"] in ["2021-04-20", "2021-04-28"]
        ]
    for pattern in (
        "赎回.{0,4}实施|实施.{0,15}赎回|到期兑付|本息兑付|提前赎回|赎回的公告",
        "摘牌|终止上市",
        "赎回结果|兑付结果",
        "停止交易|无法兑付|清偿",
    ):
        matches = [r for r in (named or docs) if re.search(pattern, r["title"])]
        if matches:
            chosen.extend([matches[0], matches[-1]])
            confirmed = [
                r
                for r in matches
                if re.search("实施|第一次|首次|结果|到期", r["title"])
            ]
            if confirmed:
                chosen.append(confirmed[0])
    return list({r["art"]: r for r in chosen}.values())


def main():
    df = inventory()
    ids = org_ids()

    def job(row):
        try:
            selected = select(row)
            for r in selected:
                fetch(r)
                # Exchange-issuer and secondary publisher are archived separately.
                download(r, ids)
            return row.ts_code, len(selected), ""
        except (OSError, ValueError, KeyError) as exc:
            return row.ts_code, 0, str(exc)[:160]

    results = []
    # As early results appear, the build can validate and investigate specific gaps.
    rows = sorted(
        df.itertuples(), key=lambda r: (r.ts_code != "128012.SZ", not r.v1, r.ts_code)
    )
    with ThreadPoolExecutor(12) as pool:
        for i, r in enumerate(pool.map(job, rows), 1):
            results.append(r)
            if i % 30 == 0:
                print(i, len(rows), flush=True)
    pd.DataFrame(results, columns=["ts_code", "selected", "error"]).to_csv(
        ARCHIVE / "dev_fetch.csv", index=False
    )
    print(
        "development collection",
        len(results),
        sum(bool(r[2]) for r in results),
        flush=True,
    )


if __name__ == "__main__":
    main()
