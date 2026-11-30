"""Fetch dated implementation schedules selected from the development disclosure index."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pandas as pd
from redemption_terms import REPORT, archive
from structured_bonds import ROOT, bonds, write

CACHE = ROOT / "issuer_schedules"


def main():
    notices = pd.read_csv(REPORT / "notices.csv", dtype=str).fillna("")
    exits = pd.read_csv(REPORT / "exits.csv", dtype=str).fillna("")
    issuers = bonds().set_index("ts_code").stk_code.str[:6]
    jobs = []
    for r in exits.itertuples():
        if r.jsl_reason not in ("强赎", "到期", "低于3千万"):
            continue
        subset = notices[
            notices.ts_code.eq(r.ts_code)
            & notices.ann_date.str.replace("-", "").le(r.ts_delist)
            & notices.ann_date.ge(
                str((pd.Timestamp(r.ts_last_trade) - pd.DateOffset(months=3)).date())
            )
            & notices.title.str.contains("赎回|兑付")
            & ~notices.title.str.contains(
                "可能|预计|不提前|意见|律师|专项|结果|理财|受托|不行使"
            )
        ]
        schedules = subset[subset.title.str.contains("实施|摘牌|到期|第一次")]
        if schedules.empty:
            schedules = subset
        if schedules.empty:
            continue
        for day in sorted({schedules.ann_date.min(), subset.ann_date.max()}):
            jobs.append(
                (
                    SimpleNamespace(ts_code=r.ts_code, name=r.name, em_notice=day),
                    issuers[r.ts_code],
                )
            )

    def fetch(job):
        row, issuer = job
        try:
            archive(row, issuer, CACHE)
        except (OSError, ValueError, AttributeError, IndexError) as exc:
            return (row.ts_code, row.em_notice, str(exc)[:220])

    with ThreadPoolExecutor(4) as pool:
        failures = [f for f in pool.map(fetch, jobs) if f]
    write(CACHE / "retrieval.json", {"requested": len(jobs), "failures": failures})
    print(f"Schedules: {len(jobs)} targeted dates, {len(failures)} failures")


if __name__ == "__main__":
    main()
