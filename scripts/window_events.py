"""Check dated issuer notices and issue terms for the isolated audit snapshot."""

import json
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from urllib.parse import urljoin

import pandas as pd
from akshare_fill import status
from reconcile_notices import title_key
from redemption_terms import page, terms
from structured_bonds import DATA, get, write
from window_sources import CACHE, END, FIELDS, HI, LO, ROOT, cohort

from quant_cb.announcements import COLUMNS
from quant_cb.v1_rules import ratio_from_clause

OUT = Path("docs/presign")
INDEX = "https://vip.stock.finance.sina.com.cn/corp/view/vCB_BulletinGather.php"
IMPLEMENT, MATURITY, WAIVE = "公告实施强赎", "公告到期赎回", "公告不强赎"
EXAMPLES = {
    "127024.SZ": "2026-05-06",
    "111005.SH": "2026-05-16",
    "118011.SH": "2026-07-15",
}
PAPER = "https://paper.cnstock.com/html/2026-05/06/content_2212537.htm"


def read(path):
    return json.loads(path.read_text(encoding="utf8"))


def contract_rows():
    pool = cohort().set_index("ts_code")
    ts = {r["ts_code"]: r for r in read(CACHE / "ts_terms.json")}
    em = {r["SECUCODE"]: r for r in read(CACHE / "em_terms.json")}
    if set(ts) != set(pool.index) or set(em) != set(pool.index):
        raise ValueError("条款档案与窗口内债券集合不符")
    [path] = (ROOT / "raw/trade_cal").glob("*.parquet")
    cal = pd.read_parquet(path)
    dates = pd.Index(
        sorted(cal.loc[cal.is_open.astype(str).eq("1"), "cal_date"].astype(str))
    )
    if not len(dates):
        raise ValueError("缺失交易日历")
    evidence, records = [], []
    for code in sorted(ts):
        issued, ref = ts[code], em[code]
        em_start = str(ref["TRANSFER_START_DATE"])[:10].replace("-", "")
        ratio, default = ratio_from_clause(issued["call_clause"])
        second, second_default = ratio_from_clause(ref["REDEEM_CLAUSE"])
        if (
            str(ref["LISTING_DATE"])[:10].replace("-", "") != issued["list_date"]
            or issued["list_date"] != pool.at[code, "list_date"]
            or dates.searchsorted(em_start)
            != dates.searchsorted(issued["conv_start_date"])
            or (ratio, default) != (second, second_default)
        ):
            raise ValueError(f"双源条款冲突 {code}")
        evidence.append(
            [
                code,
                issued["list_date"],
                issued["conv_start_date"],
                em_start,
                ratio,
                second,
                default,
                "https://tushare.pro/document/2",
                f"https://data.eastmoney.com/kzz/detail/{code[:6]}.html",
            ]
        )
        records.append(issued)
    pd.DataFrame(
        evidence,
        columns=[
            "ts_code",
            "list_date",
            "ts_conv_start",
            "em_conv_start",
            "ts_ratio",
            "em_ratio",
            "default_ratio",
            "source",
            "second_source",
        ],
    ).to_csv(OUT / "window_contracts.csv", index=False)
    return pd.DataFrame(records)


def decision(title):
    text = title_key(title, "")
    if re.search("不能|无法|未能|不确定|违约|兑付风险|风险提示", text):
        return None
    found = status(text, "")
    if found in (WAIVE, IMPLEMENT, MATURITY):
        return found
    if re.search(
        "预计|触发|满足|可能|不提前|不行使|暂不|拟|是否|议案|提议|意见|届满|期满|更正|结果|核查|法律|回售|募集资金|理财|债权人|有权",
        text,
    ):
        return None
    if re.search(
        "关于提前赎回|^提前赎回|关于实施.{1,16}赎回|最后.{0,4}赎回提示", text
    ) and text.endswith("公告"):
        return IMPLEMENT
    return None


def jobs():
    pool = cohort().set_index("ts_code")
    selected = {}
    for code, info in pool.iterrows():
        path = CACHE / "em_bonds" / END / (code + ".json")
        if not path.exists():
            raise ValueError(f"缺少东方财富公告索引 {code}")
        windows = defaultdict(list)
        for notice in read(path)["items"]:
            day, title = notice["notice_date"][:10], notice["title"]
            if info.bond_short_name not in title and not re.search(
                "可转换公司债券|可转债", title
            ):
                continue
            kind = decision(title)
            if not kind or not LO <= day.replace("-", "") <= min(
                HI, info.delist_date if pd.notna(info.delist_date) else HI
            ):
                continue
            windows[kind].append((day, title, notice["art_code"]))
        for kind, candidates in windows.items():
            candidates.sort()
            if kind != WAIVE:
                # One initial decision and the first explicit implementation schedule.
                detailed = next(
                    (row for row in candidates if re.search("实施|兑付暨摘牌", row[1])),
                    None,
                )
                candidates = (
                    candidates[:1]
                    + ([detailed] if detailed else [])
                    + [row for row in candidates if EXAMPLES.get(code) == row[0]]
                )
            for day, title, art in candidates:
                selected[code, day, kind, art] = {
                    "ts_code": code,
                    "day": day,
                    "kind": kind,
                    "title": title,
                    "art": art,
                    "issuer": info.stk_code[:6],
                    "name": info.bond_short_name,
                }
    return list(selected.values())


def fetch(job):
    cache = CACHE / "event_titles" / job["ts_code"] / (job["art"] + ".json")
    if cache.exists():
        saved = read(cache)
        if not saved["reason"] or saved.get("review_version") == 3:
            return saved
    result = {**job, "reason": "同日发行人索引未找到唯一对应公告", "review_version": 3}
    try:
        soup = page(INDEX, {"stock_str": job["issuer"], "gg_date": job["day"]})
        if not soup.select_one("#body_form_date"):
            raise ValueError("新浪缺少公告索引")
        key = title_key(job["title"], "")
        matches = {}
        seen = set()
        while True:
            for a in soup.select("a[href*=AllBulletinDetail]"):
                tr = a.find_parent("tr")
                if tr.select("td")[-1].get_text(strip=True) != job["day"]:
                    continue
                title = a.get("title", a.get_text(strip=True))
                other = title_key(title, "")
                if key == other or (
                    min(len(key), len(other)) >= 10
                    and (key.endswith(other) or other.endswith(key))
                ):
                    matches[
                        urljoin(INDEX, a["href"]).replace("http://", "https://", 1)
                    ] = title
            if matches:
                break
            next_url = next(
                (
                    urljoin(INDEX, a["href"])
                    for a in soup.select("a[href]")
                    if a.get_text(strip=True) == "下一页"
                ),
                None,
            )
            if not next_url or next_url in seen:
                break
            seen.add(next_url)
            soup = page(next_url)
        if len(matches) == 1:
            url, title = next(iter(matches.items()))
            raw = page(url)
            node = raw.select_one("#content")
            if (
                node is None
                or job["day"] not in raw.select_one("#allbulletin").get_text()
            ):
                raise ValueError("缺少带日期的正文")
            body = re.sub(r"\s", "", node.get_text(strip=True))
            named = job["name"] in job["title"] and job["name"] in title
            explicit = named and re.search(
                "关于提前赎回.{1,22}的公告|实施.{1,22}赎回暨摘牌|关于.{1,22}到期兑付",
                title,
            )
            if not named and job["name"] not in body and job["ts_code"][:6] not in body:
                result["reason"] = "发行人正文不能确认债券身份"
            elif (
                job["kind"] == IMPLEMENT
                and not explicit
                and not (
                    re.search(
                        "决定(?:本次)?行使|同意(?:本次|公司|本公司)?行使.{0,16}赎回|决定提前赎回|决定赎回|公司将.{0,12}赎回登记日|将被强制赎回|决定对.{1,24}实施提前赎回",
                        body,
                    )
                )
            ):
                result["reason"] = "正文没有明确实施决定"
            else:
                result.update(
                    reason="", second_url=url, issuer_title=title, fields=terms(body)
                )
        write(cache, result)
    except (OSError, ValueError, AttributeError, IndexError) as exc:
        result["reason"] = type(exc).__name__ + ": " + str(exc)[:160]
    return result


def cash_fields(record, reference):
    dates = record["fields"]["payment"]
    if len(dates) != 1:
        return None, None
    day = dates[0]
    # A supplier's execution start can differ from the investor payment date in Shenzhen.
    if (
        record["ts_code"].endswith(".SH")
        and day == str(reference["EXECUTE_START_DATESH"])[:10]
    ):
        return (
            day,
            f"https://data.eastmoney.com/kzz/detail/{record['ts_code'][:6]}.html",
        )
    if (record["ts_code"], record["day"], day) == (
        "127024.SZ",
        "2026-05-06",
        "2026-06-05",
    ):
        return day, PAPER
    if (record["ts_code"], record["day"], day) == (
        "128119.SZ",
        "2026-07-16",
        "2026-07-17",
    ):
        return (
            day,
            "https://disc.static.szse.cn/download/disc/disk03/finalpage/2026-07-16/365271d1-540a-4406-99f1-447ae32b593e.PDF",
        )
    return None, None


def gross_prices():
    path = CACHE / "em_redemption_prices.json"
    if not path.exists():
        params = {
            "reportName": "RPT_BOND_CB_LIST",
            "columns": "SECUCODE,NOTICE_DATE_SH,EXECUTE_PRICE_SH,INTEREST_RATE_EXPLAIN",
            "filter": f"(NOTICE_DATE_SH<='{END}')",
            "sortColumns": "SECUCODE",
            "sortTypes": 1,
            "pageSize": 500,
        }
        first = get(DATA, params)["result"]
        data = list(first["data"])
        for n in range(2, first["pages"] + 1):
            data.extend(get(DATA, {**params, "pageNumber": n})["result"]["data"])
        if len({r["SECUCODE"] for r in data}) != first["count"]:
            raise ValueError("东财赎回价分页不全")
        write(path, data)
    return {r["SECUCODE"]: r for r in read(path)}


def confirmed_net(record, quote):
    if (
        not quote
        or not quote["EXECUTE_PRICE_SH"]
        or str(quote["NOTICE_DATE_SH"])[:10] > record["day"]
    ):
        return None
    fields = record["fields"]
    gross = Decimal(str(quote["EXECUTE_PRICE_SH"]))
    amounts = {Decimal(x) for x in fields["personal_net_candidates"]}
    if {Decimal(x) for x in fields["gross"]} != {gross} or len(amounts) != 1:
        return None
    (disclosed,) = amounts
    if record["kind"] == IMPLEMENT:
        interest = gross - 100
    elif record["kind"] == MATURITY:
        coupon = re.findall(
            r"第[一二三四五六七八九十\d]+年(?:票面利率(?:为)?)?\s*(\d+(?:\.\d+)?)\s*[%％]",
            str(quote["INTEREST_RATE_EXPLAIN"]),
        )
        if not coupon:
            return None
        interest = Decimal(coupon[-1])
    else:
        return None
    checked = gross - interest * Decimal("0.20")
    if (
        checked.quantize(
            Decimal(1).scaleb(disclosed.as_tuple().exponent), rounding=ROUND_HALF_UP
        )
        == disclosed
    ):
        return str(disclosed)
    return None


def public_defaults():
    """Record the date the issuer publicly confirmed nonpayment after maturity."""
    pool = cohort().set_index("ts_code")
    results = []
    for code, info in pool.iterrows():
        for n in read(CACHE / "em_bonds" / END / (code + ".json"))["items"]:
            title, day = n["title"], n["notice_date"][:10]
            if (
                not re.search("到期无法兑付本息的公告|不能按期兑付本息的公告", title)
                or info.bond_short_name not in title
            ):
                continue
            if day.replace("-", "") < info.maturity_date or re.search(
                "预计|可能|风险|核查|受托|提示", title
            ):
                continue
            r = fetch(
                {
                    "ts_code": code,
                    "day": day,
                    "kind": "default",
                    "title": title,
                    "art": n["art_code"],
                    "issuer": info.stk_code[:6],
                    "name": info.bond_short_name,
                }
            )
            if r["reason"]:
                raise ValueError(f"违约披露尚待第二来源核查 {code} {day}")
            results.append(
                {
                    "ts_code": code,
                    "ann_date": day.replace("-", ""),
                    "event_date": day.replace("-", ""),
                    "kind": "default",
                    "supplier_maturity_date": info.maturity_date,
                    "title": title,
                    "source_url": f"https://data.eastmoney.com/notices/detail/{code[:6]}/{n['art_code']}.html",
                    "second_url": r["second_url"],
                }
            )
    return pd.DataFrame(results)


def prepare():
    OUT.mkdir(parents=True, exist_ok=True)
    contract_rows()
    candidates = jobs()
    print(f"候选公告 {len(candidates)}", flush=True)
    refs = {r["SECUCODE"]: r for r in read(CACHE / "em_terms.json")}
    prices = gross_prices()
    confirmed, missing = [], []
    with ThreadPoolExecutor(6) as executor:
        for r in executor.map(fetch, candidates):
            url = f"https://data.eastmoney.com/notices/detail/{r['ts_code'][:6]}/{r['art']}.html"
            if r["reason"]:
                missing.append([r["ts_code"], r["day"], r["title"], r["reason"], url])
                continue
            cash, cash_source = cash_fields(r, refs[r["ts_code"]])
            if cash is not None and cash < r["day"]:
                raise ValueError("公告披露日迟于预定结算日")
            confirmed.append(
                {
                    "ts_code": r["ts_code"],
                    "ann_date": r["day"].replace("-", ""),
                    "is_call": r["kind"],
                    "call_date": cash.replace("-", "") if cash else None,
                    "call_price_tax": confirmed_net(r, prices.get(r["ts_code"])),
                    "title": r["title"],
                    "source_url": url,
                    "second_url": r["second_url"],
                    "cash_source": cash_source,
                    "gross_source": f"https://data.eastmoney.com/kzz/detail/{r['ts_code'][:6]}.html"
                    if r["fields"]["personal_net_candidates"]
                    else None,
                }
            )
    df = pd.DataFrame(confirmed)
    if df.empty:
        raise ValueError("没有取得双源一致的公告")
    df.sort_values(["ts_code", "ann_date", "is_call", "source_url"]).to_csv(
        OUT / "window_calls.csv", index=False
    )
    pd.DataFrame(
        missing, columns=["ts_code", "ann_date", "title", "reason", "url"]
    ).to_csv(OUT / "window_calls_unconfirmed.csv", index=False)
    defaults = public_defaults()
    defaults.to_csv(OUT / "window_defaults.csv", index=False)
    print(df.groupby("is_call").size(), len(missing), flush=True)


def import_events(store):
    """Import verified rows into the dedicated window database."""
    if Path(store.root).resolve() != ROOT.resolve():
        raise ValueError("需要独立审计数据库")
    contracts = contract_rows()
    store.put(
        "cb_contract",
        contracts,
        {"snapshot_until": HI, "source": "窗口内 Tushare 与东财双源发行条款"},
        FIELDS,
        HI,
    )
    frame = pd.read_csv(OUT / "window_calls.csv", dtype=str)
    keys = ["ts_code", "ann_date", "is_call"]
    if frame.groupby(keys)[["call_date", "call_price_tax"]].nunique().gt(1).any().any():
        raise ValueError("同一日预定结算或税后金额发生冲突")
    records = frame.groupby(keys, as_index=False)[
        ["call_date", "call_price_tax"]
    ].first()
    store.put(
        "cb_call",
        records[COLUMNS["cb_call"]],
        {
            "partial": True,
            "snapshot_until": HI,
            "source": "东财公告与发行人正文逐条核对",
        },
        "",
        HI,
    )
    defaults = pd.read_csv(OUT / "window_defaults.csv", dtype=str)
    store.put(
        "terminal",
        defaults[COLUMNS["terminal"]],
        {
            "partial": True,
            "snapshot_until": HI,
            "source": "发行人首次确认到期未兑付，生效日取确认披露日",
        },
        "",
        HI,
    )


if __name__ == "__main__":
    prepare()
