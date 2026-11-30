"""Collect paired issuer statements for securities which ceased trading by the data cutoff."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin

import duckdb
import pandas as pd
from reconcile_notices import title_key
from redemption_terms import page
from structured_bonds import archive_bond, write
from window_sources import CACHE, END, HI, LO, ROOT, START, cohort

OUT = Path("docs/presign")
ARCHIVE = CACHE / "terminal_sources"
SINA = "https://vip.stock.finance.sina.com.cn/corp/view/vCB_BulletinGather.php"
SNAP = ROOT / "quant_cb.duckdb"


def inventory():
    with duckdb.connect(str(SNAP), read_only=True) as db:
        df = db.execute(
            """
            with all_quotes as (
                select ts_code,trade_date,vol,0 as priority from cb_daily
                union all select ts_code,trade_date,vol,1 from cb_daily_supplement
                union all select ts_code,trade_date,vol,2 from cb_daily_fix
            ), effective as (
                select ts_code,trade_date,vol from all_quotes
                qualify row_number() over(partition by ts_code,trade_date order by priority desc)=1
            ), raw as (
                select ts_code, min(trade_date) filter(where trade_date>=?) as first_bar,
                max(trade_date) as last_bar, max(trade_date) filter(where vol>0) as last_trade,
                count(*) filter(where trade_date>=?) as window_rows,
                count(*) filter(where trade_date>=? and vol>0) as active_sessions
                from effective where trade_date<=? group by ts_code
            )
            select ts_code,bond_short_name,cb_type,stk_code,list_date,
                case when delist_date<=? then delist_date end as delist_date,
                first_bar,last_bar,last_trade,window_rows,active_sessions
            from raw left join cb_basic using(ts_code)
            where window_rows>0 and coalesce(last_trade,'')<? order by ts_code
            """,
            [LO, LO, LO, HI, HI, HI],
        ).df()
    df["v1"] = df.ts_code.isin(set(cohort().ts_code))
    return df


def notices(row):
    code = row.ts_code
    path = CACHE / "em_bonds" / END / (code + ".json")
    if not path.exists():
        archive_bond((row, END), root=ARCHIVE, since_date=START)
        path = ARCHIVE / "em_bonds" / END / (code + ".json")
    return json.loads(path.read_text(encoding="utf8"))["items"]


def candidates(row):
    seen = {}
    for r in notices(row):
        title, art = r["title"], r["art_code"]
        if re.search(
            "意见|议案|预计|募集资金|理财|回售|律师|审计|可能|核查|受托管理|不提前|不行使|拟提议|征询|债权人会议|股票期权",
            title,
        ):
            continue
        if re.search(
            "摘牌|赎回|本息兑付|到期兑付|清偿|注销登记|退出登记|无法兑付|停止交易",
            title,
        ):
            day = r["notice_date"][:10]
            if START <= day <= END:
                seen.setdefault(
                    art,
                    {
                        "code": row.ts_code,
                        "name": row.bond_short_name,
                        "issuer": row.stk_code[:6],
                        "day": day,
                        "title": title,
                        "art": art,
                    },
                )
    docs = sorted(seen.values(), key=lambda r: (r["day"], r["art"]))
    if not docs:
        return []
    target = str(row.delist_date or HI)
    target = min(HI, target)
    actionable = [r for r in docs if r["day"].replace("-", "") <= target]

    def matches(pattern):
        return [r for r in actionable if re.search(pattern, r["title"])]

    chosen = []
    for pattern in (
        "赎回实施|实施.{0,20}赎回|关于提前赎回|到期兑付|本息兑付",
        "摘牌|退出登记",
        "赎回结果|兑付结果",
        "破产|清偿|无法兑付|不能按期",
    ):
        part = matches(pattern)
        if part:
            chosen.extend([part[0], part[-1]])
    if row.active_sessions == 0 or row.ts_code in (
        "127033.SZ",
        "113575.SH",
        "128044.SZ",
    ):
        chosen.extend(
            r
            for r in docs
            if re.search(
                "清偿暨摘牌|现金清偿的公告|不能按期兑付本息的公告|到期无法兑付本息的公告|退出登记暨摘牌",
                r["title"],
            )
        )
    # These issuer headlines omit the usual "关于" and "实施" phrases.
    chosen.extend(
        r
        for r in docs
        if r["art"]
        in {"AN202506241696593795", "AN202401021615929389", "AN202401041616336109"}
    )
    if not chosen:
        chosen = actionable[-1:]
    return list({r["art"]: r for r in chosen}.values())


def same_title(left, right):
    a, b = title_key(left, ""), title_key(right, "")
    return a == b or (min(len(a), len(b)) >= 8 and (a.endswith(b) or b.endswith(a)))


def sina_url(r):
    prior = CACHE / "event_titles" / r["code"] / (r["art"] + ".json")
    if prior.exists():
        old = json.loads(prior.read_text(encoding="utf8"))
        if old.get("second_url"):
            return old["second_url"]
    uri = SINA
    params = {"stock_str": r["issuer"], "gg_date": r["day"]}
    visited = set()
    while uri and uri not in visited:
        visited.add(uri)
        listing = page(uri, params)
        params = None
        urls = set()
        for a in listing.select("a[href*=AllBulletinDetail]"):
            if a.find_parent("tr").select("td")[-1].get_text(strip=True) != r["day"]:
                continue
            if same_title(r["title"], a.get("title", a.get_text(strip=True))):
                urls.add(urljoin(SINA, a["href"]).replace("http://", "https://", 1))
        if len(urls) == 1:
            return urls.pop()
        uri = next(
            (
                urljoin(SINA, a["href"])
                for a in listing.select("a[href]")
                if a.get_text(strip=True) == "下一页"
            ),
            None,
        )
    return ""


def fetch(r):
    path = ARCHIVE / "body" / r["code"] / (r["art"] + ".json")
    if path.exists():
        return
    em = f"https://xinsanban.eastmoney.com/Article/NoticeContent?id={r['art']}&pageIndex=1"
    source = {**r, "em_url": em}
    for name in ("em", "sina"):
        try:
            if name == "em":
                doc = page(em)
                node = doc.select_one("pre")
                date = pd.Timestamp(r["day"]).strftime("%Y年%m月%d日")
                if (
                    node is None
                    or date not in doc.get_text(strip=True)
                    or not same_title(
                        doc.title.get_text().split("-新三板")[0], r["title"]
                    )
                ):
                    raise ValueError("东财正文标题或公告日期不符")
            else:
                url = sina_url(r)
                if not url:
                    raise ValueError("同日发行人索引无唯一结果")
                source["sina_url"] = url
                doc = page(url)
                node = doc.select_one("#content")
                if (
                    node is None
                    or r["day"] not in doc.select_one("#allbulletin").get_text()
                ):
                    raise ValueError("新浪正文或日期缺失")
            body = re.sub(r"\s+", "", node.get_text(strip=True))
            if len(body) < 80 or (
                r["code"][:6] not in body
                and r["name"] not in body
                and r["name"] not in r["title"]
            ):
                raise ValueError("正文不足以确认证券")
            source[name] = body
        except (AttributeError, OSError, ValueError, KeyError) as error:
            source[name + "_error"] = str(error)[:180]
    write(path, source)


def main():
    jobs = []
    for row in inventory().itertuples():
        jobs.extend(candidates(row))
    print(f"核对 {len(jobs)} 份公告", flush=True)
    with ThreadPoolExecutor(8) as ex:
        for i, _ in enumerate(ex.map(fetch, jobs), 1):
            if i % 200 == 0:
                print(i, flush=True)


if __name__ == "__main__":
    main()
