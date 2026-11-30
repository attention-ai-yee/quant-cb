"""Data-only reconciliation of final trading, delisting and holder cash payment."""

import argparse
import json
import re
import unicodedata
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from functools import cache
from pathlib import Path

import duckdb
import pandas as pd
from redemption_terms import terms
from window_events import IMPLEMENT, MATURITY, confirmed_net, gross_prices
from window_terminal_sources import (
    ARCHIVE,
    CACHE,
    HI,
    LO,
    OUT,
    ROOT,
    SNAP,
    inventory,
)

from quant_cb.announcements import COLUMNS
from quant_cb.config import load
from quant_cb.store import Store

DATE = r"(20\d{2})年(\d{1,2})月(\d{1,2})日"
LABEL = r"(?:投资者(?:的)?赎回(?:款(?:项)?|资金)(?:到[账帐]|划入)日|赎回(?:款(?:项)?|资金)发放日|(?:兑付|兑息|还本付息)(?:本息)?资金发放日)"
DELIST = r"(?:摘牌(?:日期|日|时间)|终止上市(?:暨摘牌)?(?:日|日期))"
REGULAR = {IMPLEMENT, MATURITY}
DELIST_ONLY = {"110072.SH", "123099.SZ", "128085.SZ"}
RESTRUCTURE = {
    "113578.SH": "2024-01-26清偿部分现金，普通债权人5.05万元以内现金，超过部分股票和信托，1月30日摘牌。",
    "128114.SZ": "2024-01-31退出登记暨摘牌，按债权人合并债权与重整计划分层清偿。",
    "127033.SZ": "2025-09-04停止交易，9月19日起停止转股。2026-02-12支付普通债权人50,315元以内部分，余款为股票和信托，冻结等需另行处理。期末未证实全券摘牌。",
}
# Non-v1 securities still belong in the raw data inventory. The notice IDs
# below verify the outcome, with the *later* publication used as its as-of date.
EXCLUDED = {
    "132018.SH": (
        "exchangeable_maturity",
        "20240417",
        "20240409",
        "G三峡EB1到期兑付、摘牌",
        "https://static.cninfo.com.cn/finalpage/2024-03-06/1219244978.pdf",
        "https://vip.stock.finance.sina.com.cn/corp/view/vCB_AllBulletinDetail.php?id=9980040&stockid=600900",
    ),
    "132020.SH": (
        "exchangeable_maturity",
        "20241022",
        "20241018",
        "19蓝星EB到期兑付、摘牌",
        "https://static.sse.com.cn/disclosure/bond/announcement/exchangeable/c/new/2024-09-10/132020_20240910_4EI9.pdf",
        "https://epaper.cs.com.cn/zgzqb/html/2024-10/22/nw.D110000zgzqb_20241022_7-B006.htm",
    ),
    "124024.SZ": (
        "conversion_completed",
        "20251017",
        "20251017",
        "铜陵定02全部转股、实际赎回零张，10月17日摘牌",
        "https://epaper.stcn.com/pic/202510/17/1eed1033280e2dfc05d597d4340e1666.pdf",
        "https://static.cninfo.com.cn/finalpage/2025-10-17/1224717320.PDF",
    ),
}
DEFAULTS = {"128044.SZ", "113575.SH"}
OUT_FIELDS = [
    "ts_code",
    "field",
    "value",
    "ann_date",
    "kind",
    "available_after_lag",
    "source",
    "source2",
    "title",
]


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def norm(body):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", body))


def dates(body, patterns):
    out = set()
    for pattern in patterns:
        for y, m, d in re.findall(pattern, body):
            try:
                out.add(pd.Timestamp(int(y), int(m), int(d)).strftime("%Y%m%d"))
            except ValueError:
                continue
    return out


def values(body):
    day = dates(
        body,
        [
            LABEL + r"(?:期)?(?:[:为是]|定于|为:){0,3}" + DATE,
            DATE
            + r"(?:[(][^()]{1,5}[)])?(?:为|将为|系)(?:投资者赎回(?:款|资金)到[账帐]日|赎回款(?:项)?到达[^,。;]{0,21}(?:持有人|投资者)(?:的)?资金[账帐]户(?:日|之日)?[,.。])",
            r"赎回资金到[账帐]日[(](?:持有人|投资者)资金[账帐]户[)][:为]{0,2}" + DATE,
        ],
    )
    delist = dates(
        body,
        [
            DELIST + r"(?:[:为是]|为:){0,3}" + DATE,
            r"(?:自|于|在)"
            + DATE
            + r"(?:[（(][^()]{1,5}[)）])?(?:起|开市起|开市)?(?:将在|在|从|于)?(?:上海证券交易所|深圳证券交易所|上交所|深交所|本所)?(?:予以|进行|正式|被)?(?:摘牌|终止上市)",
            r"自"
            + DATE
            + r"起,?(?:本?公司(?:发行)?的)?[“\"]?[^。;,（）()起]{0,12}[”\"]?(?:[(]债券代码[:]?\d+[)])?将在(?:上海证券交易所|深圳证券交易所|上交所|深交所)摘牌",
            r"自"
            + DATE
            + r"起在(?:上海证券交易所|深圳证券交易所)[(]以下简称[^)]{1,12}[)]摘牌",
            r"(?:摘牌时间|终止上市暨摘牌日|终止上市暨摘牌时间)[:为]{0,2}" + DATE,
        ],
    )
    f = terms(body)
    amounts = set(f["personal_net_candidates"])
    # Only the personal tax line explicitly labels the net domestic individual amount.
    for section in re.split(r"[。]", body):
        if ("20%" in section or "个人" in section) and not re.search(
            "非居民|QFII", section
        ):
            amounts.update(
                re.findall(
                    r"(?:实际(?:派发|发放|支付|兑付)(?:的)?(?:每张)?(?:赎回|本息|兑付)?(?:金额|本息|价款|价格)?|实际赎回价格)(?:为|:)?(?:人民币|人民)?(1\d{2}(?:\.\d+)?)元(?:人民币)?(?:/张)?[(](?:扣税后|税后)[)]",
                    section,
                )
            )
    for match in re.finditer(
        r"赎回实际可得(?:为)?(?:人民币)?(1\d{2}(?:\.\d+)?)元(?:/张)?", body
    ):
        context = body[max(match.start() - 130, 0) : match.start()]
        if (
            "个人" in context
            and "20%" in context
            and "QFII" not in context
            and "境外" not in context
        ):
            amounts.add(match[1])
    # Published tax paragraphs often put the personal rate in a preceding sentence.
    # Exclude foreign/corporate paragraphs; use an actual per-bond net stated in yuan.
    for seg in re.split(
        r"(?:\([一二三四1234]\)|[1234][、.])(?=对于|根据|对|关于)", body
    ):
        if not ("个人" in seg or "自然人" in seg) or "20%" not in seg:
            continue
        for m in re.finditer(
            r"(?:实际(?:每张)?(?:赎回|派发|兑付)(?:的)?(?:价格|价款|金额|本息|价)?|(?:扣税后|税后)(?:的)?(?:每张)?(?:实际)?(?:赎回|派发|兑付)?(?:价格|金额|本息|价)?)[:为]{0,2}(?:人民币)?(1\d{2}(?:\.\d+)?)元",
            seg,
        ):
            ctx = seg[max(0, m.start() - 100) : m.end() + 40]
            if re.search(r"20%|个人|自然人|税后|扣税", ctx) and not re.search(
                r"企业投资者|境外机构|QFII|居民企业", ctx
            ):
                amounts.add(m[1])
    return {
        "cash_date": day,
        "delist": delist,
        "net": {
            str(Decimal(a).normalize()) if Decimal(a) % 1 else str(int(Decimal(a)))
            for a in amounts
        },
    }, f


def relevant(row, r, body, siblings):
    # The bond news barcode can also carry another bond of the same issuer.
    if any(
        other in r["title"]
        for other in siblings
        if other != row.bond_short_name and other not in row.bond_short_name
    ):
        return False
    identity = row.bond_short_name in r["title"] or row.ts_code[:6] in r["title"]
    return identity or (
        (row.ts_code[:6] in body[:210] or row.bond_short_name in body[:210])
        and not re.search("回售|另行|其他债券", r["title"])
    )


def documents(row, siblings, since=LO, until=HI):
    for path in sorted((ARCHIVE / "body" / row.ts_code).glob("*.json")):
        r = read(path)
        if not since <= r["day"].replace("-", "") <= until:
            continue
        sources = {}
        for key, url in (("em", "em_url"), ("sina", "sina_url")):
            b = norm(r.get(key, ""))
            if b and relevant(row, r, b, siblings):
                sources[r[url]] = b
        cnpath = ARCHIVE / "cn" / row.ts_code / path.name
        if cnpath.exists():
            cn = read(cnpath)
            b = norm(cn.get("body", ""))
            if b and relevant(row, r, b, siblings):
                sources[cn["url"]] = b
        if row.ts_code == "128053.SZ" and r["day"] == "2025-02-07":
            # The Sina rendition is an image. The dated China Securities Journal
            # published the same issuer notice with the actual investor payment.
            import requests
            from bs4 import BeautifulSoup
            from structured_bonds import write

            url = "https://epaper.cs.com.cn/zgzqb/html/2025-02/07/nw.D110000zgzqb_20250207_7-B030.htm"
            saved = ARCHIVE / "china_securities_journal_128053.json"
            if not saved.exists():
                resp = requests.get(url, timeout=12)
                resp.raise_for_status()
                pub = norm(BeautifulSoup(resp.content, "html.parser").get_text())
                if (
                    "尚荣转债" not in pub
                    or "到期兑付资金发放日为2025年2月17日" not in pub
                ):
                    raise ValueError("尚荣转债中证报来源不匹配")
                write(saved, {"url": url, "body": pub})
            sources[url] = read(saved)["body"]
        if sources:
            yield r, sources


def field_checks(row, r, sources, day, kind, reference, quote):
    stamp = r["day"].replace("-", "")
    detail = f"https://data.eastmoney.com/kzz/detail/{row.ts_code[:6]}.html"
    data = defaultdict(lambda: defaultdict(set))
    evid_url = (
        f"https://data.eastmoney.com/notices/detail/{row.ts_code[:6]}/{r['art']}.html"
    )
    for url, body in sources.items():
        vals, f = values(body)
        if "派发赎回款" in body:
            vals["cash_date"].update(dates(body, [r"赎回发放日[:为]{1,2}" + DATE]))
        vals["cash_date"].update(
            dates(body, [r"(?:持有人|投资者)(?:赎回)?资金到[账帐]日[:为]{0,2}" + DATE])
        )
        if kind == MATURITY and "持有人" in body and "资金账户" in body:
            vals["cash_date"].update(dates(body, [r"资金发放日[:为]{1,2}" + DATE]))
        # Some Shenzhen implementation plans use month/day throughout; resolve
        # only dates in the same or next calendar month as that actual notice.
        for mo, day_num in re.findall(
            r"投资者赎回款到账日[:为](\d{1,2})月(\d{1,2})日", body
        ):
            payment = datetime(int(stamp[:4]), int(mo), int(day_num))
            distance = (payment - datetime.strptime(stamp, "%Y%m%d")).days
            if 0 <= distance <= 62:
                vals["cash_date"].add(payment.strftime("%Y%m%d"))
        for key, candidates in vals.items():
            if len(candidates) == 1:
                val = next(iter(candidates))
                data[key][val].add(url)
                if (
                    key == "cash_date"
                    and row.ts_code.endswith(".SH")
                    and refdate(reference, "EXECUTE_START_DATESH") == val
                ):
                    data[key][val].add(detail)
                if (
                    key == "delist"
                    and val == day
                    and reference
                    and refdate(reference, "DELIST_DATE") == day
                    and val <= HI
                ):
                    data[key][val].add(detail)
                if key == "net" and kind in REGULAR:
                    rec = {
                        "fields": {**f, "personal_net_candidates": [val]},
                        "day": r["day"],
                        "kind": kind,
                    }
                    if confirmed_net(rec, quote):
                        data[key][val].add(detail)
    for key, matches in data.items():
        valid = [(val, urls) for val, urls in matches.items() if len(urls) >= 2]
        if len(valid) != 1 or len(matches) != 1:
            continue
        val, urls = valid[0]
        if key == "delist" and day and val != day:
            continue
        # A redemption outcome is usable for cash only when the issuer explicitly
        # says the investor is paid. A security's last trade and record dates differ.
        ordered = sorted(
            urls, key=lambda u: (0 if "cninfo" in u else 1 if "sina" in u else 2, u)
        )
        yield {
            "ts_code": row.ts_code,
            "ann_date": stamp,
            "kind": kind,
            "field": key,
            "value": val,
            "available_after_lag": lagged(stamp),
            "source": ordered[0],
            "source2": ordered[1],
            "title": r["title"],
        }
    if row.ts_code in RESTRUCTURE and re.search("清偿|退出登记", r["title"]):
        url = next(iter(sources))
        other = next((u for u in sources if u != url), evid_url)
        yield {
            "ts_code": row.ts_code,
            "ann_date": stamp,
            "kind": "restructuring",
            "field": "holder_specific",
            "value": RESTRUCTURE[row.ts_code],
            "available_after_lag": lagged(stamp),
            "source": url,
            "source2": other,
            "title": r["title"],
        }


@cache
def lagged(day):
    return (
        datetime.strptime(day, "%Y%m%d") + timedelta(days=load().announcement_lag_days)
    ).strftime("%Y%m%d")


def refdate(ref, key):
    return str((ref or {}).get(key) or "")[:10].replace("-", "")


def info_from_database():
    with duckdb.connect(str(SNAP), read_only=True) as db:
        calls = db.execute(
            "select * exclude(fetched_at) from cb_call where available_date<=? order by ts_code, ann_date",
            [HI],
        ).df()
        private = db.execute(
            """select ts_code,bond_short_name,cb_type,list_date,delist_date
            from cb_basic where delist_date between ? and ? and not exists
            (select 1 from cb_daily d where d.ts_code=cb_basic.ts_code and d.trade_date between ? and ?)
            order by ts_code""",
            [LO, HI, LO, HI],
        ).df()
        names = db.execute(
            "select stk_code,bond_short_name from cb_basic where stk_code is not null and bond_short_name is not null"
        ).df()
    return calls, private, names.groupby("stk_code").bond_short_name.agg(set).to_dict()


def prepare():
    df = inventory()
    calls, private, siblings = info_from_database()
    refs = {r["SECUCODE"]: r for r in read(CACHE / "em_terms.json")}
    quotes = gross_prices()
    default_rows = pd.read_csv(OUT / "window_defaults.csv", dtype=str).set_index(
        "ts_code"
    )
    verified = pd.read_csv(OUT / "window_calls.csv", dtype=str)
    results, ledger = [], []
    if not df.ts_code.is_unique or set(df.loc[~df.v1, "ts_code"]) != set(EXCLUDED):
        raise ValueError("原始成交退出集合或证券边界变化，请核验后更新证据")
    for row in df.itertuples():
        code = row.ts_code
        day = row.delist_date or ""
        ref = refs.get(code)
        old = calls[(calls.ts_code == code) & (calls.is_call.isin(REGULAR))]
        kind = old.is_call.iloc[-1] if len(old) else ""
        status = (
            "default"
            if code in DEFAULTS
            else "restructuring"
            if code in RESTRUCTURE
            else "delisting"
            if code in DELIST_ONLY
            else "redemption"
            if kind and day
            else "scheduled_after_cutoff"
            if kind
            else "outside_v1"
        )
        fieldrows = []
        if code in EXCLUDED:
            status, confirmed, actual, title, url1, url2 = EXCLUDED[code]
            if actual != day:
                raise ValueError(f"范围外终止日期冲突 {code}")
            fieldrows.append(
                {
                    "ts_code": code,
                    "field": "delist",
                    "value": actual,
                    "ann_date": confirmed,
                    "kind": status,
                    "available_after_lag": lagged(confirmed),
                    "source": url1,
                    "source2": url2,
                    "title": title,
                }
            )
        for r, sources in documents(row, siblings.get(row.stk_code, set())):
            if code in EXCLUDED or status in ("default", "restructuring", "delisting"):
                k = status
            else:
                k = kind
            fieldrows.extend(
                field_checks(row, r, sources, day, k, ref, quotes.get(code))
            )
        # Retain a trace to the pre-existing two-source verification for each known payment field.
        for v in verified[
            verified.ts_code.eq(code) & verified.is_call.isin(REGULAR)
        ].itertuples():
            for field, col, source in (
                ("cash_date", "call_date", "cash_source"),
                ("net", "call_price_tax", "gross_source"),
            ):
                val = getattr(v, col)
                if pd.notna(val):
                    second = getattr(v, source, "")
                    second = (
                        second
                        if pd.notna(second) and second
                        else (v.second_url if hasattr(v, "second_url") else "")
                    )
                    first = (
                        v.issuer_url
                        if hasattr(v, "issuer_url")
                        else getattr(v, "second_url", "")
                    )
                    if not first or not second or second == first:
                        continue
                    fieldrows.append(
                        {
                            "ts_code": code,
                            "ann_date": v.ann_date,
                            "kind": v.is_call,
                            "field": field,
                            "value": str(Decimal(str(val)).normalize())
                            if field == "net" and Decimal(str(val)) % 1
                            else (
                                str(int(Decimal(str(val))))
                                if field == "net"
                                else str(val).replace("-", "")
                            ),
                            "available_after_lag": lagged(v.ann_date),
                            "source": first,
                            "source2": second,
                            "title": getattr(v, "title", "已核两源公告"),
                        }
                    )
        if status == "default":
            rec = default_rows.loc[code]
            fieldrows.append(
                {
                    "ts_code": code,
                    "ann_date": rec.ann_date,
                    "kind": "default",
                    "field": "default",
                    "value": rec.event_date,
                    "available_after_lag": lagged(rec.ann_date),
                    "source": rec.source_url,
                    "source2": rec.second_url,
                    "title": rec.title,
                }
            )
        fieldrows.sort(key=lambda r: (r["ann_date"], r["field"], r["value"]))
        known = {}
        for f in fieldrows:
            k = f["field"]
            if known.get(k) != f["value"]:
                ledger.append(f)
                known[k] = f["value"]
        event = next(
            (f for f in fieldrows if f["field"] == "delist" and f["value"] == day), {}
        )
        pay = known.get("cash_date", "")
        net = known.get("net", "")
        # Capture schedules already in the database even when their original disclosure
        # was in the inherited pre-window history.
        original = old.dropna(subset=["call_date"])
        if not pay and len(original):
            pay = str(original.call_date.iloc[-1])
        original = old.dropna(subset=["call_price_tax"])
        if not net and len(original):
            net = str(original.call_price_tax.iloc[-1])
        results.append(
            {
                **{k: getattr(row, k) for k in df.columns},
                "status": status,
                "call_status": kind,
                "terminal_known_on": event.get("ann_date", ""),
                "issuer_cash_date": pay,
                "personal_net": net,
                "resolution": RESTRUCTURE.get(
                    code, EXCLUDED.get(code, ("", "", "", ""))[3]
                ),
            }
        )
    result = pd.DataFrame(results).fillna("")
    led = pd.DataFrame(ledger, columns=OUT_FIELDS).fillna("")
    result.to_csv(OUT / "window_terminal_inventory.csv", index=False)
    led.to_csv(OUT / "window_terminal_ledger.csv", index=False)
    # Structured holder-specific terms come exclusively from the 11 February disclosure.
    # The later issuer results below verify past cash payment without backdating it.
    special = next(
        (
            f
            for f in ledger
            if f["ts_code"] == "127033.SZ" and f["field"] == "holder_specific"
        ),
        None,
    )
    if not special or special["ann_date"] != "20260211":
        raise ValueError("中装现金清偿文件日期未核实")
    body = read(ARCHIVE / "cn" / "127033.SZ" / "AN202602101819859718.json")["body"]
    z = norm(body).replace(",", "")
    if any(
        w not in z for w in ["192590200元", "1213318.26元", "50315元", "2026年2月12日"]
    ):
        raise ValueError("中装清偿金额与公告不同")
    record = {
        "ts_code": "127033.SZ",
        "ann_date": "20260211",
        "pay_date": "20260212",
        "claim_per_bond": str(100 + Decimal("1213318.26") / (Decimal(192590200) / 100)),
        "cash_limit_yuan": "50315",
        "cash_per_bond_net": None,
        "cash_per_bond_estimate": str(100 + Decimal("0.63") * (1 - Decimal("0.20"))),
        "estimate_method": "ordinary_interest_tax_20pct",
        "principal_per_bond": "100",
        "interest_per_bond": "0.63",
    }
    historical = [
        {
            "ts_code": "113578.SH",
            "ann_date": "20240122",
            "pay_date": "20240126",
            "claim_per_bond": None,
            "cash_limit_yuan": "50500",
            "cash_per_bond_net": None,
        },
        {
            "ts_code": "128114.SZ",
            "ann_date": "20240131",
            "pay_date": "20240131",
            "claim_per_bond": "100.14",
            "principal_per_bond": "100",
            "interest_per_bond": "0.14",
            "cash_limit_yuan": "100000",
            "cash_per_bond_net": None,
        },
    ]
    if any(
        result.loc[result.ts_code.eq(r["ts_code"]), "active_sessions"].item() != 0
        for r in historical
    ):
        raise ValueError("跨期重整证券有可成交行情，需单独核对")
    closing = led[led.field.isin(["delist", "default"]) & led.value.le(HI)]
    actually_closed = set(result.loc[result.delist_date.ne(""), "ts_code"]) | DEFAULTS
    if set(closing.ts_code) != actually_closed:
        raise ValueError("已摘牌或违约集合与逐券证据台账不符")
    if set(led.loc[led.field.eq("holder_specific"), "ts_code"]) != set(RESTRUCTURE):
        raise ValueError("重整处置证据不完整")
    for code in result.loc[
        result.status.isin(["redemption", "scheduled_after_cutoff"]), "ts_code"
    ]:
        dated = led[led.ts_code.eq(code) & led.field.eq("cash_date")]
        if not dated.available_after_lag.le(dated.value).any():
            raise ValueError(f"缺少支付前可用的到账日披露 {code}")
    if not (
        result.status.ne("outside_v1").all()
        and result[
            result.status.isin(
                [
                    "redemption",
                    "delisting",
                    "exchangeable_maturity",
                    "conversion_completed",
                ]
            )
        ]
        .terminal_known_on.ne("")
        .all()
    ):
        raise ValueError("有证券的终止记录未取得两源证据")
    pd.DataFrame([record, *historical]).to_csv(
        OUT / "window_terminal_restructuring.csv", index=False
    )
    private.to_csv(OUT / "window_terminal_no_bars.csv", index=False)
    print(result.groupby(["v1", "status"]).size().to_string())
    for status in ("redemption", "delisting", "scheduled_after_cutoff"):
        s = result[result.status == status]
        print(
            status,
            len(s),
            {
                k: int(s[k].ne("").sum())
                for k in ("terminal_known_on", "issuer_cash_date", "personal_net")
            },
        )
    return result, led


def import_terminal(db):
    if Path(db.root).resolve() != ROOT.resolve():
        raise ValueError("终止台账仅可导入独立审计库")
    inv = (
        pd.read_csv(OUT / "window_terminal_inventory.csv", dtype=str)
        .fillna("")
        .set_index("ts_code")
    )
    led = pd.read_csv(OUT / "window_terminal_ledger.csv", dtype=str)
    if led.ann_date.gt(HI).any() or led.ann_date.lt(LO).any():
        raise ValueError("公告在审计区间外")
    terminals = []
    callrows = {}
    existing = db.db.execute(
        "select * exclude(fetched_at) from cb_call where available_date<=?", [HI]
    ).df()
    prior = {(r.ts_code, r.ann_date, r.is_call): r for r in existing.itertuples()}
    for r in led.itertuples():
        detail = inv.loc[r.ts_code]
        if (
            r.field == "delist"
            and detail.status
            in (
                "delisting",
                "redemption",
                "exchangeable_maturity",
                "conversion_completed",
                "restructuring",
            )
            and r.value <= HI
            and detail.delist_date == r.value
        ):
            terminals.append(
                {
                    "ts_code": r.ts_code,
                    "ann_date": r.ann_date,
                    "event_date": r.value,
                    "kind": "redemption"
                    if detail.status == "exchangeable_maturity"
                    else detail.status,
                }
            )
        if r.field not in ("cash_date", "net") or r.kind not in REGULAR:
            continue
        key = (r.ts_code, r.ann_date, r.kind)
        if key not in callrows:
            old = prior.get(key)
            callrows[key] = {
                "ts_code": r.ts_code,
                "ann_date": r.ann_date,
                "is_call": r.kind,
                "call_date": old.call_date if old else None,
                "call_price_tax": old.call_price_tax if old else None,
                "signal_asof": old.available_date if old else r.ann_date,
            }
        col = "call_date" if r.field == "cash_date" else "call_price_tax"
        known = callrows[key][col]
        if pd.notna(known) and (
            str(known) != r.value
            if col == "call_date"
            else Decimal(str(known)) != Decimal(r.value)
        ):
            raise ValueError(f"同日已存字段冲突 {key} {col} {known} / {r.value}")
        callrows[key][col] = r.value
    source = {
        "partial": True,
        "snapshot_until": HI,
        "source": "窗口末笔成交逐券核查：发行人双渠道公告、实际摘牌及投资者支付字段",
    }
    restructuring = pd.read_csv(OUT / "window_terminal_restructuring.csv", dtype=str)
    for r in restructuring.itertuples():
        # The cross-window cases have a separately evidenced formal delisting.
        # Zhongzhuang did not delist: here the event is its conditional payment.
        if not inv.loc[r.ts_code, "delist_date"]:
            terminals.append(
                {
                    "ts_code": r.ts_code,
                    "ann_date": r.ann_date,
                    "event_date": r.pay_date,
                    "kind": "restructuring",
                }
            )
    if len(restructuring):
        db.put("restructuring", restructuring, source, "", HI)
    if terminals:
        frame = (
            pd.DataFrame(terminals)
            .sort_values("ann_date")
            .drop_duplicates(["ts_code", "event_date"])
        )
        db.put("terminal", frame[COLUMNS["terminal"]], source, "", HI)
    if callrows:
        frame = pd.DataFrame(callrows.values())
        db.put("cb_call", frame[COLUMNS["cb_call"] + ["signal_asof"]], source, "", HI)
    print("终止", len(terminals), "支付披露", len(callrows))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["prepare", "import"])
    args = parser.parse_args()
    if args.operation == "prepare":
        prepare()
    else:
        database = Store(ROOT)
        try:
            import_terminal(database)
        finally:
            database.db.close()
