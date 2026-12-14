"""Collect public sources independently, then reconcile only with immutable closes."""

import argparse
import gzip
import hashlib
import json
import math
import re
import time
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd
import requests

from forward_cb.equity_reserve import STOCK, em_fresh, equity
from forward_cb.state import active_state
from quant_cb.config import load
from quant_cb.strategy import instrument_mask
from server.board.pulse import TZ, publish
from server.public_backup.collect import (
    CODE,
    SINA,
    TENCENT,
    F,
    ascode,
    dfcode,
    listed_on,
    parse_tx,
    same_session,
)
from server.public_backup.compare import complete, digest, read
from server.reserve.review import inactive_evidence

CSI = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
EM = "https://push2.eastmoney.com/api/qt/ulist.np/get"
INDICES = ("000832.SH", "000985.SH")
PRICE = ("open", "high", "low", "close")


class Sources:
    def __init__(self, folder):
        self.folder = folder
        self.seen = []
        self.faults = []
        self.http = requests.Session()
        self.http.headers["User-Agent"] = "quant-cb-reserve/1.0"

    def get(self, name, url, params=None):
        for attempt in range(2):
            try:
                r = self.http.get(
                    url, params=params, timeout=(4, 9), allow_redirects=False
                )
                if r.status_code != 200:
                    raise requests.HTTPError(f"HTTP {r.status_code}", response=r)
                break
            except requests.RequestException as exc:
                if attempt or (
                    exc.response is not None and 400 <= exc.response.status_code < 500
                ):
                    raise
                time.sleep(1)
        path = self.folder / (name + ".gz")
        if path.exists():
            raise ValueError("重复的采集批次")
        path.write_bytes(gzip.compress(r.content, mtime=0))
        self.seen.append(
            {
                "url": r.url,
                "file": path.name,
                "sha256": digest(path),
                "at": datetime.now(TZ).isoformat(timespec="seconds"),
            }
        )
        return r.content

    def collect(self, fn, name):
        try:
            return fn()
        except (
            requests.RequestException,
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            AttributeError,
        ) as exc:
            self.faults.append(name + "/" + type(exc).__name__)
            return {}

    def tencent(self, codes):
        answer = {}
        for i in range(0, len(codes), 55):
            symbols = ",".join(dfcode(c) for c in codes[i : i + 55])
            text = self.get(f"tx-{i}", TENCENT + symbols).decode("gb18030")
            rows = parse_tx(text)
            if (
                any(text.count("v_" + dfcode(k) + "=") != 1 for k in rows)
                or rows.keys() & answer.keys()
            ):
                raise ValueError("腾讯正股重复")
            answer.update(rows)
        return answer

    def eastmoney(self, codes):
        answer = {}
        for i in range(0, len(codes), 48):
            query = ",".join(
                ("1." if c.endswith(".SH") else "0.") + c[:6] for c in codes[i : i + 48]
            )
            r = self.get(
                f"em-{i}",
                EM,
                {
                    "secids": query,
                    "fields": "f12,f13,f14,f2,f5,f124,f17,f15,f16",
                    "fltt": 2,
                },
            )
            result = json.loads(r)
            if result["rc"] != 0:
                raise ValueError("东方财富报价错误")
            for row in result["data"]["diff"]:
                code = str(row["f12"]) + {1: ".SH", 0: ".SZ"}[row["f13"]]
                if code in answer:
                    raise ValueError("东方财富正股重复")
                answer[code] = row
        return answer

    def sina(self, codes):
        # Share-level volume. Tencent and Eastmoney report only rounded lots.
        wanted = set(codes)
        found = {}
        count = int(
            json.loads(
                self.get("sina-count", SINA + "getHQNodeStockCount", {"node": "hs_a"})
            )
        )
        if not 0 < count < 12000:
            raise ValueError("新浪名录数量异常")
        seen = set()
        for page in range(1, math.ceil(count / 80) + 5):
            params = {
                "node": "hs_a",
                "num": 80,
                "page": page,
                "asc": 1,
                "sort": "symbol",
                "_s_r_a": "page",
            }
            time.sleep(0.2)
            raw = self.get(f"sina-{page}", SINA + "getHQNodeDataSimple", params)
            rows = json.loads(raw.decode("gb18030"))
            if not rows:
                break
            if not isinstance(rows, list) or len(rows) > 80:
                raise ValueError("新浪分页异常")
            for row in rows:
                symbol = row["symbol"]
                if symbol in seen:
                    raise ValueError("新浪分页重复")
                seen.add(symbol)
                code = ascode(symbol)
                if code in wanted:
                    found[code] = row
            if len(found) == len(wanted):
                break
        return found

    def csi(self, code, day):
        stamp = day.replace("-", "")
        result = json.loads(
            self.get(
                "csi-" + code[:6],
                CSI,
                {"indexCode": code[:6], "startDate": stamp, "endDate": stamp},
            )
        )
        rows = result.get("data")
        if not rows:
            return {}
        if (
            len(rows) != 1
            or rows[0]["indexCode"] != code[:6]
            or rows[0]["tradeDate"] != stamp
        ):
            raise ValueError("中证行情日期或代码不符")
        return rows[0]


def index_row(tx, em, csi, day):
    if not tx or not same_session(tx, day):
        return None
    confirmations = []
    vals = dict(zip(PRICE, [float(tx[i]) for i in (5, 33, 34, 3)], strict=True))
    if not all(math.isfinite(v) and v > 0 for v in vals.values()):
        return None
    if em and em_fresh(em, day):
        confirmations.append(
            ("eastmoney", [em[x] for x in ("f17", "f15", "f16", "f2")])
        )
    if csi:
        confirmations.append(("csindex", [csi[k] for k in PRICE]))
    if not confirmations or any(
        not math.isclose(v, float(c), abs_tol=0.00501, rel_tol=0)
        for _, src in confirmations
        for v, c in zip(vals.values(), src, strict=True)
    ):
        return None
    return {**vals, "support": "+".join(k for k, _ in confirmations)}


def public_source(path, day):
    doc = read(path / "manifest.json")
    if (
        doc["observation"] != day
        or not complete(doc)
        or digest(path / "public.csv") != doc["public_csv_sha256"]
    ):
        raise ValueError("转债备用采集尚未完整或摘要错误")
    issuers = {}
    for r in doc["sources"]:
        key = r["file"]
        if (
            Path(key).name != key
            or (path / key).is_symlink()
            or digest(path / key) != r["sha256_file"]
        ):
            raise ValueError("转债原始凭证不符")
        if re.fullmatch(r"em-catalog-\d+\.gz", key):
            for item in json.loads(gzip.decompress((path / key).read_bytes()))[
                "result"
            ]["data"]:
                if not (CODE.fullmatch(item["SECUCODE"]) and listed_on(item, day)):
                    continue
                if item["SECUCODE"] in issuers:
                    raise ValueError("重复的发行人名录")
                stock = str(item["CONVERT_STOCK_CODE"])
                issuers[item["SECUCODE"]] = stock + (
                    ".SH" if stock.startswith("6") else ".SZ"
                )
    if not issuers or not all(STOCK.fullmatch(c) for c in issuers.values()):
        raise ValueError("无法确认正股集合")
    bars = pd.read_csv(path / "public.csv")
    if not bars.date.eq(day).all() or bars.code.duplicated().any():
        raise ValueError("备用行情日期或唯一性错误")
    traded = bars.loc[bars.vol.gt(0)]
    if (
        traded.empty
        or not traded.sina_matching_fields.eq(7).all()
        or not traded.same_day_tencent.all()
        or len(traded) != doc["traded"]
    ):
        raise ValueError("转债成交行情缺少双源佐证")
    return issuers, traded.loc[:, ["code", *F]].rename(
        columns={"code": "ts_code"}
    ).assign(trade_date=day.replace("-", ""))


def load_catalog(state, day):
    batches = sorted(
        p.parent
        for p in (state / "forward-inputs").glob("*/manifest.json")
        if p.parent.name <= day
    )
    if not batches:
        raise ValueError("无可用发行人基准")
    folder = batches[-1]
    item = read(folder / "manifest.json")
    if digest(folder / "cb_basic.parquet") != item["files"]["cb_basic.parquet"]:
        raise ValueError("发行人目录摘要错误")
    b = pd.read_parquet(folder / "cb_basic.parquet")
    listed = (
        b.list_date.notna()
        & b.list_date.le(day.replace("-", ""))
        & b.delist_date.fillna("99999999").ge(day.replace("-", ""))
    )
    return b.loc[listed], folder.name


def normalize(source, required, day):
    ids = sorted(required)
    tx = source.collect(lambda: source.tencent(ids + list(INDICES)), "tencent")
    em = source.collect(lambda: source.eastmoney(ids + list(INDICES)), "eastmoney")
    sina = source.collect(lambda: source.sina(ids), "sina")
    stocks = []
    gaps = {}
    suspended = []
    stamp = day.replace("-", "")
    for c in ids:
        try:
            reason, values = equity(tx.get(c), em.get(c), sina.get(c), day)
        except (TypeError, IndexError, OverflowError, KeyError, ValueError):
            reason, values = "bad_record", None
        if values:
            stocks.append({"ts_code": c, "trade_date": stamp, **values})
        elif reason == "zero_volume":
            suspended.append(c)
        else:
            gaps[c] = reason
    indices = []
    for c in INDICES:
        csi = source.collect(lambda c=c: source.csi(c, day), "csindex-" + c[:6])
        try:
            quote = index_row(tx.get(c), em.get(c), csi, day)
        except (TypeError, IndexError, OverflowError, KeyError, ValueError):
            quote = None
        if quote:
            indices.append({"ts_code": c[:6] + ".CSI", "trade_date": stamp, **quote})
    return (
        pd.DataFrame(stocks, columns=["ts_code", "trade_date", "close", "vol"]),
        pd.DataFrame(indices, columns=["ts_code", "trade_date", *PRICE, "support"]),
        gaps,
        suspended,
    )


def reconcile(left, right, fields, tol):
    """Return actual matched keys and failures, never count a missing side as a match."""
    a, b = (
        table.set_index("ts_code", verify_integrity=True).loc[:, fields]
        for table in (left, right)
    )
    delta = a.subtract(b)
    ok = delta.abs().le(tol).all(axis=1)
    return int(ok.sum()), sorted(delta.index[~ok])


def compare(state, day, stocks, indices, bonds, halt, required):
    batch = state / "forward-inputs" / day
    if not (batch / "manifest.json").is_file():
        return None
    manifest = read(batch / "manifest.json")

    def frame(name):
        path = batch / (name + ".parquet")
        if manifest["day"] != day or digest(path) != manifest["files"][path.name]:
            raise ValueError(f"{day} {name} 归档凭证错误")
        df = pd.read_parquet(path)
        if (
            name != "cb_basic"
            and not df.trade_date.astype(str).eq(day.replace("-", "")).all()
        ):
            raise ValueError("正式行情日期不一致")
        return df

    basic = frame("cb_basic")
    scope = set(basic.loc[instrument_mask(basic, load().universe), "ts_code"])
    raw = frame("cb_daily")
    traded = raw[raw.vol.gt(0) & raw.ts_code.isin(scope)]
    prices = frame("daily")
    # Only compare listed A-share issuers. Non-listed instrument codes cannot be stock bars.
    prices = prices[prices.ts_code.isin(required)]
    events = frame("suspend_d")
    stopped = set(events.loc[events.suspend_type.eq("S"), "ts_code"]) & required
    indices_main = frame("index_daily")
    cb, missing_cb = reconcile(bonds, traded, list(F), 0.00051)
    eq, missing_eq = reconcile(stocks, prices, ["close", "vol"], 0.00051)
    ix, missing_ix = reconcile(indices, indices_main, list(PRICE), 0.00501)
    gaps = {
        "bonds": missing_cb,
        "equities": missing_eq,
        "indices": missing_ix,
        "suspensions": sorted(set(halt) ^ stopped),
    }
    return {
        "verified": cb + eq + ix,
        "bonds": cb,
        "equities": eq,
        "indices": ix,
        "mismatch": gaps,
        "divergences": sum(map(len, gaps.values())),
        "reference": digest(batch / "manifest.json"),
    }


def review_capture(base, state, archived, *, require_sealed):
    """Resolve monitoring only. Never rewrite the source report or eligibility pointer."""
    path = archived.parent
    day = path.parent.name
    date.fromisoformat(day)
    doc = read(archived)
    summary = doc["summary"]
    if (
        summary["date"] != day
        or doc["schema"] != 1
        or not summary["bonds_ready"]
        or not summary["indices_ready"]
        or doc["issuer_conflicts"]
        or not doc["missing"]
        or set(doc["missing"].values()) != {"wrong_timestamp"}
    ):
        raise ValueError("不属于摘牌时间戳复核范围")
    if not re.fullmatch(r"\d{6}-\d{6}", doc["capture"]):
        raise ValueError("公开行情编号错误")
    capture = base / "quant-cb-public-quotes" / day / doc["capture"]
    if digest(capture / "manifest.json") != doc["public_manifest_sha256"]:
        raise ValueError("原转债采集摘要错误")
    for name, value in doc["files"].items():
        if (
            Path(name).name != name
            or (path / name).is_symlink()
            or digest(path / name) != value
        ):
            raise ValueError("备用归档摘要错误")
    active, public_bonds = public_source(capture, day)
    evidence = inactive_evidence(
        state,
        day,
        capture,
        doc["reference_catalog"],
        active,
        doc["missing"],
        path,
        doc["raw"],
    )
    if set(evidence) != set(doc["missing"]):
        raise ValueError("未能逐一核实正股时间戳缺口")

    def frame(key):
        name = key + ".parquet"
        if name not in doc["files"]:
            raise ValueError("备用归档缺少行情摘要")
        return pd.read_parquet(path / name)

    stocks, indices, bonds = frame("equities"), frame("indices"), frame("bonds")
    if not bonds.reset_index(drop=True).equals(
        public_bonds.sort_values("ts_code").reset_index(drop=True)
    ):
        raise ValueError("转债归档与公开批次不符")
    union = set(stocks.ts_code) | set(doc["zero_volume"]) | set(evidence)
    if (
        sorted(union) != doc["universe"]
        or len(union) != summary["required"]
        or len(stocks) + len(doc["zero_volume"]) + len(evidence) != len(union)
        or not set(active.values()) <= union
        or len(stocks) != summary["equities"]
        or len(bonds) != summary["bonds"]
        or len(indices) != summary["indices"]
    ):
        raise ValueError("复核覆盖的证券集合不符")
    matched = compare(state, day, stocks, indices, bonds, doc["zero_volume"], union)
    if matched is None:
        if require_sealed:
            raise ValueError("正式日批次尚未封存")
    elif matched["divergences"] or matched["verified"] != len(stocks) + len(
        indices
    ) + len(bonds):
        raise ValueError("备用归档和正式批次存在差异")
    result = {
        "review": "inactive-issuer-v1",
        "date": day,
        "original": digest(archived),
        "excluded": evidence,
        "primary_comparison": matched,
    }
    key = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    output = path.parent / "reviews" / path.name / (key + ".json")
    if not output.exists():
        publish(output, result)
    elif read(output) != result:
        raise ValueError("复核凭证已被修改")
    return {
        **summary,
        "ready": True,
        "equities_ready": False,
        "retrospective": require_sealed or summary["retrospective"],
        "directory": path.name,
        "manifest_sha256": result["original"],
        "review_sha256": digest(output),
        "excluded": len(evidence),
        "verified": matched["verified"] if matched else None,
        "divergences": matched["divergences"] if matched else None,
    }


def review_day(base, day):
    state = active_state(base / "quant-cb")
    root = base / "quant-cb-reserve"
    folder = root / day
    newest = read(root / "latest.json")
    pointer = read(folder / "closing.json")
    paths = sorted(folder.glob("*/manifest.json"))
    if (
        not paths
        or pointer["directory"] != paths[-1].parent.name
        or pointer["manifest_sha256"] != digest(paths[-1])
    ):
        raise ValueError("最新备用批次摘要不符")
    reports = []
    for manifest in paths:
        doc = read(manifest)
        if doc["summary"]["retrospective"] or doc["summary"]["ready"]:
            continue
        report = review_capture(base, state, manifest, require_sealed=True)
        reports.append(report)
        print(
            day,
            report["directory"],
            "verified",
            report["verified"],
            "excluded",
            report["excluded"],
        )
    if not reports or reports[-1]["directory"] != pointer["directory"]:
        raise ValueError("没有可补审的最后一批收盘归档")
    result = reports[-1]
    if newest["date"] == day and newest["directory"] == result["directory"]:
        publish(root / "latest.json", result)
    return result


def collect(base, day, *, clock=None):
    now = clock or datetime.now(TZ)
    if date.fromisoformat(day) > now.date():
        raise ValueError("不得采集未来日期")
    canonical = base / "quant-cb"
    state = active_state(canonical)
    folder = base / "quant-cb-reserve"
    captures = sorted((base / "quant-cb-public-quotes" / day).glob("*/manifest.json"))
    if not captures:
        raise ValueError(f"{day} 缺少同日转债归档")
    capture = captures[-1].parent
    meta = read(captures[-1])
    if meta.get("status") == "closed" and meta.get("exchange_open") is False:
        print(f"{day} exchange closed")
        return None
    issuers, bonds = public_source(capture, day)
    catalog, origin = load_catalog(state, day)
    scoped = catalog.loc[instrument_mask(catalog, load().universe)]
    expected = {c for c in catalog.stk_code if STOCK.fullmatch(str(c))}
    required = expected | set(issuers.values())
    if not required:
        raise ValueError("正股清单为空")
    known = scoped.set_index("ts_code", verify_integrity=True).stk_code.to_dict()
    conflicts = sorted(
        k for k in issuers.keys() & known.keys() if issuers[k] != known[k]
    )
    parent = folder / day
    parent.mkdir(exist_ok=True, parents=True)
    key = now.strftime("%H%M%S-%f") + "-" + digest(captures[-1])[:10]
    with TemporaryDirectory(dir=parent) as tmp:
        directory = Path(tmp) / "observed"
        directory.mkdir()
        raw = Sources(directory)
        equities, indices, gaps, halt = normalize(raw, required, day)
        for name, df in (
            ("bonds", bonds),
            ("equities", equities),
            ("indices", indices),
        ):
            df.sort_values("ts_code").to_parquet(
                directory / (name + ".parquet"), index=False
            )
        reconciliation = compare(state, day, equities, indices, bonds, halt, required)
        seen = datetime.now(TZ)
        matches = reconciliation or {}
        differences = matches.get("mismatch", {})
        summary = {
            "date": day,
            "at": seen.isoformat(timespec="seconds"),
            "bonds": len(bonds),
            "equities": len(equities),
            "indices": len(indices),
            "verified": matches.get("verified"),
            "divergences": matches.get("divergences"),
            "suspended": len(halt),
            "required": len(required),
            "bonds_ready": bool(
                len(bonds) and not conflicts and not differences.get("bonds")
            ),
            "equities_ready": bool(
                len(equities)
                and not (
                    conflicts
                    or gaps
                    or differences.get("equities")
                    or differences.get("suspensions")
                )
            ),
            "indices_ready": bool(
                len(indices) == len(INDICES) and not differences.get("indices")
            ),
            "retrospective": day != seen.date().isoformat(),
        }
        summary["ready"] = all(
            summary[f"{asset}_ready"] for asset in ("equities", "indices", "bonds")
        )
        files = {t.name: digest(t) for t in directory.iterdir()}
        receipt = {
            "schema": 1,
            "summary": summary,
            "raw": raw.seen,
            "files": files,
            "sources_failed": raw.faults,
            "primary_comparison": reconciliation,
            "reference_catalog": origin,
            "public_manifest_sha256": digest(captures[-1]),
            "capture": capture.name,
            "universe": sorted(required),
            "issuer_conflicts": conflicts,
            "missing": gaps,
            "zero_volume": sorted(halt),
            "units": {
                "equities": "unadjusted close in CNY, volume in lots of 100 shares",
                "bonds": "unadjusted prices in CNY, volume in lots of 10, amount in CNY 10000",
                "indices": "rounded to 0.01 for corroboration only, not B1 accounting",
            },
        }
        publish(directory / "manifest.json", receipt)
        directory.rename(parent / key)
    pointer = dict(
        summary, directory=key, manifest_sha256=digest(parent / key / "manifest.json")
    )
    if not summary["retrospective"]:
        # Latest observation for this day is authoritative even if it invalidates a previous pass.
        publish(parent / "closing.json", pointer)
    if (
        not summary["ready"]
        and not conflicts
        and gaps
        and set(gaps.values()) == {"wrong_timestamp"}
        and summary["indices_ready"]
        and summary["bonds_ready"]
    ):
        try:
            pointer = review_capture(
                base, state, parent / key / "manifest.json", require_sealed=False
            )
        except (ValueError, KeyError, OSError, TypeError) as exc:
            print(f"{day} delisting still unconfirmed: {type(exc).__name__}")
    current = folder / "latest.json"
    if not current.exists() or read(current)["date"] <= day:
        publish(current, pointer)
    print(json.dumps(pointer, ensure_ascii=False))
    if (gaps and not pointer["ready"]) or raw.faults or conflicts:
        print(
            "Gaps",
            list(gaps.items())[:6],
            "optional or failed sources",
            raw.faults,
            "conflicts",
            conflicts[:6],
        )
    if reconciliation:
        print("Cross-check", json.dumps(reconciliation)[:900])
    return pointer


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, default=Path("/var/lib"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--day", type=date.fromisoformat)
    mode.add_argument("--review-day", type=date.fromisoformat)
    args = parser.parse_args()
    now = datetime.now(TZ)
    day = str(args.day or now.date())
    import fcntl

    folder = args.base / "quant-cb-reserve"
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.review_day:
            result = review_day(args.base, str(args.review_day))
        elif args.day is None and now.hour < 15:
            # A retry after midnight must verify the failed batch, never fetch the next day's quotes.
            latest = folder / "latest.json"
            if not latest.is_file() or read(latest)["ready"]:
                return 0
            result = review_day(args.base, read(latest)["date"])
        else:
            result = collect(args.base, day, clock=now)
    return int(result is not None and not result["ready"])


if __name__ == "__main__":
    raise SystemExit(main())
