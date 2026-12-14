"""Explain pre-open equity timestamps for same-day bond delistings.

These receipts only classify archive coverage. They never produce a stock
quote, mark a suspension, or change the signed fallback's closing.json.
"""

import gzip
import json
import math
import re
from datetime import date, datetime

import pandas as pd

from forward_cb.equity_reserve import TZ, securities
from server.public_backup.compare import delisting_evidence, digest, read


def zero_quotes(raw, sources, candidates, day):
    """Only same-date pre-open timestamps with both dated volumes explicitly zero."""
    found = {k: {} for k in ("tx", "em", "sina")}
    for item in sources:
        name = item["file"]
        match = re.fullmatch(r"(tx|em|sina)-\d+\.gz", name)
        if not match:
            continue
        path = raw / name
        if path.is_symlink() or digest(path) != item["sha256"]:
            raise ValueError("备用报价原文摘要错误")
        source = match[1]
        for code, r in securities(source, gzip.decompress(path.read_bytes())):
            if code not in candidates:
                continue
            if code in found[source]:
                raise ValueError("备用正股报价重复")
            found[source][code] = r
    verified = {}
    for stock in candidates:
        tx, em, sina = (found[k].get(stock) for k in ("tx", "em", "sina"))
        if not tx or not em:
            continue
        t = datetime.strptime(tx[30], "%Y%m%d%H%M%S").replace(tzinfo=TZ)
        e = datetime.fromtimestamp(int(em["f124"]), TZ)
        if any(
            v.date().isoformat() != day or (v.hour, v.minute) >= (9, 30) for v in (t, e)
        ):
            continue
        volumes = [float(tx[6]), float(em["f5"])]
        if sina is not None:
            volumes.append(float(sina["volume"]))
        if not all(math.isfinite(x) and x == 0 for x in volumes):
            continue
        verified[stock] = {
            "tencent": t.isoformat(),
            "eastmoney": e.isoformat(),
            "volumes": volumes,
        }
    return verified


def inactive_evidence(state, day, public, reference, active, gaps, raw, sources):
    """Require explicit same-day confirmation from both catalogs and no exposure."""
    candidates = {k for k, v in gaps.items() if v == "wrong_timestamp"} - set(
        active.values()
    )
    if not candidates:
        return {}
    info = read(public / "manifest.json")
    if not info.get("effective_delistings"):
        return {}
    if (
        info["observation"] != day
        or digest(public / "public.csv") != info["public_csv_sha256"]
    ):
        raise ValueError("摘牌复核所用转债行情摘要错误")
    listed = {}
    for r in info["sources"]:
        name = r["file"]
        if not re.fullmatch(r"em-catalog-\d+\.gz", name):
            continue
        path = public / name
        if path.is_symlink() or digest(path) != r["sha256_file"]:
            raise ValueError("摘牌目录摘要错误")
        for item in json.loads(gzip.decompress(path.read_bytes()))["result"]["data"]:
            code = item["SECUCODE"]
            if code in listed:
                raise ValueError("重复发行人记录")
            listed[code] = item.get("CONVERT_STOCK_CODE")
    market = state / "market" / day
    if not (market / "summary.json").is_file():
        return {}
    if read(market / "summary.json")["day"] != day:
        raise ValueError("行情日期不符")
    quotes = pd.read_csv(public / "public.csv").set_index("code", verify_integrity=True)
    bars = pd.read_csv(market / "cb_daily.csv", dtype={"trade_date": str}).set_index(
        "ts_code", verify_integrity=True
    )
    stamp = day.replace("-", "")
    if (
        bars.empty
        or not bars.trade_date.eq(stamp).all()
        or not quotes.date.eq(day).all()
    ):
        raise ValueError("摘牌核验行情日期不符")
    basic = pd.read_csv(market / "cb_basic.csv")
    confirmed = {
        r["code"] for r in delisting_evidence(info, public, basic, bars, quotes, day)
    }

    # The reserve may have been captured before the matching official close.
    # Use its actual reference catalog and the last sealed book before that close.
    date.fromisoformat(reference)
    catalog = state / "forward-inputs" / reference
    receipt = read(catalog / "manifest.json")
    if (
        reference > day
        or receipt["day"] != reference
        or digest(catalog / "cb_basic.parquet") != receipt["files"]["cb_basic.parquet"]
    ):
        raise ValueError("原始发行人基准不符")
    old = pd.read_parquet(catalog / "cb_basic.parquet")
    previous = reference if reference < day else receipt["previous"]
    date.fromisoformat(previous)
    days = state / "forward-v1/days"
    book = days / previous
    if previous != max(
        (
            p.parent.name
            for p in days.glob("????-??-??/meta.json")
            if p.parent.name < day
        ),
        default=None,
    ):
        return {}
    meta = read(book / "meta.json")
    exposure = set()
    for f in ("holdings.csv", "orders.csv"):
        if meta["day"] != previous or digest(book / f) != meta["hashes"][f]:
            raise ValueError("前一日持仓或挂单摘要不符")
        exposure.update(pd.read_csv(book / f).code)

    related = old.loc[
        old.list_date.le(stamp) & old.delist_date.fillna("99999999").ge(stamp)
    ]
    result = {}
    stale = zero_quotes(raw, sources, candidates, day)
    for stock, ticks in stale.items():
        bonds = set(related.loc[related.stk_code.eq(stock), "ts_code"])
        if not bonds or bonds & exposure or not bonds <= confirmed:
            continue
        if any(str(listed.get(bond)) != stock[:6] for bond in bonds):
            continue
        # An existing daily bar (even of zero volume) belongs to normal stock checks.
        current = state / "forward-inputs" / day
        if (current / "manifest.json").is_file():
            official = read(current / "manifest.json")
            prices = current / "daily.parquet"
            if (
                official["day"] != day
                or official["previous"] != previous
                or digest(prices) != official["files"][prices.name]
                or digest(market / "cb_daily.csv") != official["quotes_sha256"]
            ):
                raise ValueError("当日正式行情摘要错误")
            if stock in set(pd.read_parquet(prices, columns=["ts_code"]).ts_code):
                continue
        result[stock] = {
            **ticks,
            "bonds": sorted(bonds),
            "delist_date": day,
            "previous": previous,
            "primary_catalog_sha256": digest(market / "cb_basic.csv"),
            "previous_receipt_sha256": digest(book / "meta.json"),
            "reference_receipt_sha256": digest(catalog / "manifest.json"),
        }
    return result
