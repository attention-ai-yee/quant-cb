"""Archive CNINFO disclosure indexes for the development data investigation.

Run from the repository root. Each query is independently count-checked; a
complete search result is evidence of retrieval, not of market-wide coverage.
"""

import argparse
import calendar
import json
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

import requests

ENDPOINT = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
ROOT = Path("data/public_notices")
QUERIES = {
    "bond_category": ("", "category_kzzq_szsh"),
    "redemption": ("赎回", ""),
    "stop_trading": ("停止交易", ""),
    "suspend_cb": ("转债 停牌", ""),
    "suspend_convertible": ("可转换公司债券 停牌", ""),
    "resume_cb": ("转债 复牌", ""),
    "delist_cb": ("转债 摘牌", ""),
    "delist_convertible": ("可转换公司债券 摘牌", ""),
}


def request_page(kind, lo, hi, page, plate="", order="asc", sort="time"):
    word, category = QUERIES[kind]
    params = {
        "pageNum": page,
        "pageSize": 30,
        "column": "szse",
        "tabName": "fulltext",
        "searchkey": word,
        "category": category,
        "seDate": f"{lo}~{hi}",
        "sortName": sort,
        "sortType": order,
        "plate": plate,
        "isHLtitle": "false",
    }
    for attempt in range(3):
        try:
            response = requests.post(ENDPOINT, data=params, timeout=25)
            response.raise_for_status()
            result = response.json()
            if not isinstance(result.get("totalAnnouncement"), int):
                raise TypeError("Missing CNINFO total")
            return result
        except (requests.RequestException, ValueError, TypeError):
            if attempt == 2:
                raise
            time.sleep(2**attempt)


def collect(kind, lo, hi):
    first = request_page(kind, lo, hi, 1)
    count = first["totalAnnouncement"]
    if count > 900 and hi > lo:
        return split(kind, lo, hi)
    items = first["announcements"] or []
    for page in range(2, math.ceil(count / 30) + 1):
        response = request_page(kind, lo, hi, page)
        items.extend(response["announcements"] or [])
    # Time sorting is not stable within a date on this site. A missing
    # distinct row requires a smaller interval, not accepting a short page.
    distinct = {(r["announcementId"], r["secCode"]) for r in items}
    if len(items) != count or len(distinct) != count:
        if hi > lo:
            return split(kind, lo, hi)
        # Equal timestamps can move between pages. Union disjoint board queries
        # and both sort directions, checking against the original full-day total.
        recovered = {(r["announcementId"], r["secCode"]): r for r in items}
        for plate in ("shmb", "shkcp", "szmb", "szcy"):
            for order in ("asc", "desc"):
                first = request_page(kind, lo, hi, 1, plate, order)
                board_rows = list(first["announcements"] or [])
                for n in range(2, math.ceil(first["totalAnnouncement"] / 30) + 1):
                    board_rows.extend(
                        request_page(kind, lo, hi, n, plate, order)["announcements"]
                        or []
                    )
                recovered.update(
                    {(r["announcementId"], r["secCode"]): r for r in board_rows}
                )
                if len(recovered) == count:
                    break
            if len(recovered) == count:
                break
        if len(recovered) != count:
            for n in range(1, math.ceil(count / 30) + 1):
                extra = (
                    request_page(kind, lo, hi, n, sort="code")["announcements"] or []
                )
                recovered.update(
                    {(r["announcementId"], r["secCode"]): r for r in extra}
                )
        if len(recovered) != count:
            raise ValueError(f"{kind} {lo} unique={len(recovered)} expected={count}")
        items = list(recovered.values())
    return [
        {
            "id": r["announcementId"],
            "issuer": r["secCode"],
            "name": r["secName"],
            "time": r["announcementTime"],
            "title": re.sub("<[^>]+>", "", r["announcementTitle"]),
            "path": r["adjunctUrl"],
        }
        for r in items
    ]


def split(kind, lo, hi):
    mid = lo + (hi - lo) // 2
    return collect(kind, lo, mid) + collect(kind, mid + timedelta(days=1), hi)


def archive(job):
    kind, lo, hi = job
    p = ROOT / "index" / kind / f"{lo}_{hi}.json"
    if p.exists():
        return
    rows = collect(kind, lo, hi)
    p.parent.mkdir(exist_ok=True, parents=True)
    temp = p.with_suffix(".tmp")
    temp.write_text(
        json.dumps(
            {
                "source": ENDPOINT,
                "query": QUERIES[kind],
                "since": str(lo),
                "until": str(hi),
                "count": len(rows),
                "items": rows,
            },
            ensure_ascii=False,
        ),
        encoding="utf8",
    )
    temp.replace(p)


if __name__ == "__main__":
    from quant_cb.config import load

    parser = argparse.ArgumentParser()
    parser.add_argument("kinds", nargs="+", choices=list(QUERIES))
    parser.add_argument("--since", default="2015-01-13")
    parser.add_argument("--until", default="2023-12-29")
    args = parser.parse_args()
    cfg = load()
    start, end = cfg.guard(args.since), cfg.guard(args.until)
    jobs = []
    for kind in args.kinds:
        lo = start
        while lo <= end:
            hi = min(
                end, date(lo.year, lo.month, calendar.monthrange(lo.year, lo.month)[1])
            )
            jobs.append((kind, lo, hi))
            lo = hi + timedelta(days=1)
    errors = []

    def attempt(job):
        try:
            archive(job)
        except (TypeError, ValueError, requests.RequestException) as exc:
            return (job, str(exc))

    with ThreadPoolExecutor(max_workers=3) as pool:
        for i, err in enumerate(pool.map(attempt, jobs), 1):
            if err:
                errors.append(err)
            if i % 50 == 0:
                print(i, "/", len(jobs), flush=True)
    print("Failed query windows:", errors, flush=True)
    raise SystemExit(bool(errors))
