"""Validate independent, same-close stock data for the forward feed only."""

import gzip
import hashlib
import io
import json
import math
import os
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import pandas as pd

TZ = ZoneInfo("Asia/Shanghai")
STOCK = re.compile(r"(?:[03]\d{5}\.SZ|6\d{5}\.SH)")
ORIGINS = {
    "tx": "qt.gtimg.cn",
    "em": "push2.eastmoney.com",
    "sina": "vip.stock.finance.sina.com.cn",
}
FIELDS = "ts_code,trade_date,close,vol"


def same_session(tx, day):
    return bool(
        re.fullmatch(r"\d{14}", tx[30])
        and tx[30][:8] == day.replace("-", "")
        and "150000" <= tx[30][8:] < "240000"
    )


def em_fresh(row, day):
    t = datetime.fromtimestamp(int(row["f124"]), TZ)
    return t.date().isoformat() == day and t.hour >= 15


def equity(tx, em, sina, day):
    """Two timestamped quotes plus exact amount in shares. No guesses on suspended names."""
    if not tx or not em:
        return "missing_source", None
    if not same_session(tx, day) or not em_fresh(em, day):
        return "wrong_timestamp", None
    tv, ev = float(tx[6]), float(em["f5"])
    # Verified against individual share counts. For 688, Tencent field 6 is in shares.
    star = tx[2].startswith("688")
    if star:
        tv /= 100
    if tv == ev == 0:
        if sina and float(sina["volume"]) > 0:
            return "trades_disagree", None
        return "zero_volume", None
    if not min(tv, ev) > 0 or not sina:
        return "missing_volume", None
    if not re.fullmatch(
        r"(?:1[5-9]|2[0-3]):[0-5]\d:[0-5]\d", str(sina.get("ticktime"))
    ):
        return "undated_sina", None
    raw_shares = float(sina["volume"])
    if not raw_shares.is_integer():
        return "invalid_share_count", None
    sv = raw_shares / 100
    if (
        not math.isfinite(sv)
        or sv <= 0
        or not math.isfinite(tv + ev)
        or abs(ev - sv) > 0.500001
        or abs(tv - sv) > (0.00051 if star else 0.500001)
    ):
        return "volume_difference", None
    for i, k, s in [
        (3, "f2", "trade"),
        (5, "f17", "open"),
        (33, "f15", "high"),
        (34, "f16", "low"),
    ]:
        vals = [float(tx[i]), float(em[k]), float(sina[s])]
        if (
            not all(math.isfinite(p) and p > 0 for p in vals)
            or max(vals) - min(vals) > 0.00051
        ):
            return "price_difference", None
    if (
        not float(tx[34])
        <= min(float(tx[3]), float(tx[5]))
        <= max(float(tx[3]), float(tx[5]))
        <= float(tx[33])
    ):
        return "invalid_ohlc", None
    return "confirmed", {"close": float(tx[3]), "vol": sv}


def observed(value, day, now):
    stamp = datetime.fromisoformat(value)
    if (
        not stamp.tzinfo
        or stamp > now
        or stamp.astimezone(TZ).date() != day
        or stamp.astimezone(TZ).hour < 15
    ):
        raise ValueError("备用记录不是当日收盘后已观察数据")
    return stamp


def payload(path, sha):
    if path.is_symlink() or not path.is_file():
        raise ValueError("备用源凭证不存在或不是普通文件")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != sha:
        raise ValueError("备用原始响应摘要错误")
    return raw


def securities(source, raw):
    if source == "tx":
        for symbol, fields in re.findall(
            r'v_((?:sh|sz)\d{6})="([^"]*)";', raw.decode("gb18030")
        ):
            values = fields.split("~")
            if len(values) < 38 or values[2] != symbol[2:]:
                raise ValueError("备用腾讯证券代码错误")
            yield symbol[2:] + "." + symbol[:2].upper(), values
    elif source == "em":
        data = json.loads(raw)
        if data["rc"] != 0:
            raise ValueError("备用东方财富状态异常")
        for row in data["data"]["diff"]:
            yield str(row["f12"]) + {0: ".SZ", 1: ".SH"}[row["f13"]], row
    else:
        for row in json.loads(raw.decode("gb18030")) or []:
            symbol = row["symbol"]
            yield symbol[2:] + "." + symbol[:2].upper(), row


def read_stocks(directory, day, issuers, suspended, *, now=None):
    now = now or datetime.now(TZ)
    base = Path(directory) / str(day)
    pointer = base / "closing.json"
    if pointer.is_symlink() or not pointer.is_file():
        raise ValueError(f"{day} 无当日备用正股日线")
    label = json.loads(pointer.read_bytes())
    if not re.fullmatch(r"\d{6}-\d{6}-[0-9a-f]{10}", label["directory"]):
        raise ValueError("备用批次编号不正确")
    batch = base / label["directory"]
    if base.is_symlink() or batch.is_symlink():
        raise ValueError("备用路径不正确")
    receipt = label["manifest_sha256"]
    doc = json.loads(payload(batch / "manifest.json", receipt))
    stat = doc["summary"]
    end = observed(stat["at"], day, now)
    if (
        doc["schema"] != 1
        or stat["date"] != str(day)
        or stat["retrospective"] is not False
        or stat["equities_ready"] is not True
        or doc["issuer_conflicts"]
        or doc["missing"]
    ):
        raise ValueError("备用正股批次不满足接续条件")
    stamp = day.strftime("%Y%m%d")
    stocks = {c for c in issuers if STOCK.fullmatch(str(c))}
    if not stocks or sorted(stocks) != doc["universe"]:
        raise ValueError("备用正股名录与实际发行人集合不一致")
    if not suspended.empty and (
        not suspended.trade_date.astype(str).eq(stamp).all()
        or suspended.ts_code.isna().any()
    ):
        raise ValueError("正式停牌表日期不符")
    halted = (
        set(suspended.loc[suspended.suspend_type.eq("S"), "ts_code"]) & stocks
        if not suspended.empty
        else set()
    )
    if sorted(halted) != doc["zero_volume"]:
        raise ValueError("备用正股零成交与正式停牌表不符")
    catalog = {k: {} for k in ORIGINS}
    for record in doc["raw"]:
        match = re.fullmatch(r"(tx|em|sina)-\d+\.gz", record["file"])
        if not match:
            continue
        source = match[1]
        origin = urlsplit(record["url"])
        if origin.scheme != "https" or origin.hostname != ORIGINS[source]:
            raise ValueError("备用来源错误")
        observed(record["at"], day, end)
        raw = gzip.decompress(payload(batch / record["file"], record["sha256"]))
        for code, row in securities(source, raw):
            if code not in stocks:
                continue
            if code in catalog[source]:
                raise ValueError("备用原始报价重复")
            catalog[source][code] = row
    rows = []
    for c in sorted(stocks):
        why, value = equity(
            *(catalog[k].get(c) for k in ("tx", "em", "sina")), str(day)
        )
        if c in halted and why == "zero_volume":
            continue
        if c in halted or why != "confirmed":
            raise ValueError(f"{day} {c} 备用行情未核实 {why}")
        rows.append({"ts_code": c, "trade_date": stamp, **value})
    if not rows:
        raise ValueError("无成交正股")
    result = pd.DataFrame(rows)
    field = "equities.parquet"
    cached = pd.read_parquet(io.BytesIO(payload(batch / field, doc["files"][field])))
    if not result.equals(cached.reset_index(drop=True)):
        raise ValueError("备用日线与原始报价不一致")
    return result, receipt


def stocks_for_feed(client, day, issuers, suspended):
    """Fail over only for a missing stock response, never to bypass a data conflict."""
    from .continuity import Provider, key_for

    params = {"trade_date": day.strftime("%Y%m%d")}
    directory = os.getenv("QUANT_CB_STOCK_RESERVE")
    try:
        frame = client.frame("daily", params, FIELDS)
    except ValueError:
        if (
            not directory
            or not isinstance(client, Provider)
            or not client.log
            or client.log[-1].get("source") != "unavailable"
            or client.log[-1].get("query_sha256") != key_for("daily", params, FIELDS)
        ):
            raise
        problem = client.log[-1]["problem"]
    else:
        if not directory or not isinstance(client, Provider) or not frame.empty:
            return frame
        problem = "empty"
    data, receipt = read_stocks(directory, day, issuers, suspended)
    note = {
        "api": "daily",
        "day": str(day),
        "query_sha256": key_for("daily", params, FIELDS),
        "problem": problem,
        "source": "equity-reserve",
        "receipt_sha256": receipt,
        "scope": "active_issuers",
        "rows": len(data),
    }
    client.log.append(note)
    print("provider-continuity " + json.dumps(note, sort_keys=True), flush=True)
    return data
