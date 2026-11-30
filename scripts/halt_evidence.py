"""Verify effective trading stops in issuer HTML against actual bond sessions."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urljoin

import duckdb
import pandas as pd
from redemption_terms import REPORT, page
from structured_bonds import ROOT, bonds, write

SINA = "https://vip.stock.finance.sina.com.cn/corp/view/vCB_BulletinGather.php"
NOTICE = re.compile("停牌|复牌|停止交易|终止交易|暂停上市|不再交易")
DAY = r"20\d{2}年\d{1,2}月\d{1,2}日"
STOP = "停止交易|不再交易|终止交易"
SUSP = "停牌|暂停交易"
RESUME = "复牌|恢复交易"


def effective(body, name, date, action):
    """Require explicit full date, actual action and bond in the same clause."""
    text = re.sub(r"\s+", "", body)
    yr, mo, dy = map(int, [date[:4], date[4:6], date[6:8]])
    target = rf"{yr}年0?{mo}月0?{dy}日"
    for clause in re.split("[。；;\n]", text):
        if re.search(
            "盘中|可能|预计|拟申请|不停牌|不予停牌|未停牌|不涉及|是否", clause
        ):
            continue
        for m in re.finditer(target, clause):
            span = clause[max(0, m.start() - 100) : m.end() + 90]
            if not re.search(re.escape(name) + "|可转债|可转换公司债券", span):
                continue
            # Exclude an unrelated year/date or subject between date and action.
            between = (
                r"(?:(?!\d{1,2}月\d{1,2}日|股票|转股|最后交易日|不停牌)[^。；;]){0,20}"
            )
            if re.search(target + between + f"(?:{action})", span) or re.search(
                f"(?:{action})(?:日|起始日期|起始日|日期|时间)(?:为|是|：|:)*" + target,
                span,
            ):
                return span
    return ""


def issuer_notices(job):
    issuer, day = job
    out = ROOT / "sina_halts" / issuer / (day + ".json")
    if out.exists():
        return
    soup = page(SINA, {"stock_str": issuer, "gg_date": day})
    if not soup.select_one("#body_form_date"):
        raise ValueError("缺少查询结果")
    docs = []
    for a in soup.select("a[href*=AllBulletinDetail]"):
        if a.find_parent("tr").select("td")[-1].get_text(strip=True) != day:
            raise ValueError("超出查询日期")
        title = a.get_text(strip=True)
        if not NOTICE.search(title) or re.search(
            "前一交易日|盘中|核查意见|律师", title
        ):
            continue
        url = urljoin(SINA, a["href"])
        section = page(url).select_one("#content")
        if section is not None:
            docs.append(
                {
                    "date": day,
                    "title": title,
                    "url": url,
                    "body": section.get_text(strip=True),
                }
            )
    write(out, {"issuer": issuer, "day": day, "items": docs})


def main():
    gaps = pd.read_csv(REPORT / "no_trade_intervals.csv", dtype=str)
    exits = pd.read_csv(REPORT / "exits.csv", dtype=str).set_index("ts_code")
    notices = pd.read_csv(REPORT / "notices.csv", dtype=str)
    pool = bonds().set_index("ts_code")
    with duckdb.connect("data/quant_cb.duckdb", read_only=True) as db:
        calendar = [
            d[0]
            for d in db.execute(
                "select distinct cal_date from trade_cal where is_open='1' and cal_date<='20231229' order by 1"
            ).fetchall()
        ]
    jobs = set()
    intervals = []
    for r in gaps.itertuples():
        name = pool.loc[r.ts_code, "bond_short_name"]
        issuer = pool.loc[r.ts_code, "stk_code"][:6]
        next_i = calendar.index(r.last_session) + 1
        resume = calendar[next_i] if next_i < len(calendar) else ""
        terminal = (
            r.ts_code in exits.index
            and exits.loc[r.ts_code, "ts_last_trade"] < r.first_session
        )
        intervals.append((r, issuer, name, resume, terminal))
        if terminal:
            continue
        related = notices[
            notices.ts_code.eq(r.ts_code)
            & notices.title.str.contains(NOTICE)
            & ~notices.title.str.contains("盘中|前一交易日|律师|核查")
        ]
        for date in [r.first_session, resume]:
            if date:
                since = str((pd.Timestamp(date) - pd.Timedelta(days=16)).date())
                until = str(pd.Timestamp(date).date())
                jobs.update(
                    (issuer, d)
                    for d in related.ann_date[related.ann_date.between(since, until)]
                )
                jobs.add((issuer, until))

    def attempt(job):
        try:
            issuer_notices(job)
        except (ValueError, OSError) as exc:
            return f"{job} {exc}"

    with ThreadPoolExecutor(3) as pool_threads:
        errors = [e for e in pool_threads.map(attempt, sorted(jobs)) if e]
    out = []
    for r, issuer, name, resume, terminal in intervals:
        docs = []
        for p in sorted((ROOT / "sina_halts" / issuer).glob("*.json")):
            docs += json.loads(p.read_text(encoding="utf8"))["items"]
        terms = ROOT / "sina_issuer_terms" / (r.ts_code + ".json")
        if terms.exists():
            docs += json.loads(terms.read_text(encoding="utf8"))["items"]
        for date, action in [
            (r.first_session, "stop"),
            (r.first_session, "suspend"),
            (resume, "resume"),
        ]:
            if not date or (terminal and action != "stop"):
                continue
            for doc in sorted(docs, key=lambda d: d["date"]):
                if doc["date"].replace("-", "") > date or not (
                    name in doc["body"] or r.ts_code[:6] in doc["body"]
                ):
                    continue
                snippet = effective(
                    doc["body"],
                    name,
                    date,
                    {"stop": STOP, "suspend": SUSP, "resume": RESUME}[action],
                )
                if snippet:
                    out.append(
                        {
                            "ts_code": r.ts_code,
                            "ann_date": doc["date"].replace("-", ""),
                            "event_date": date,
                            "action": action,
                            "first_session": r.first_session,
                            "last_session": r.last_session,
                            "expected_resume": resume,
                            "terminal": terminal,
                            "source_url": doc["url"],
                            "second_url": "https://tushare.pro/document/2?doc_id=187",
                            "quote": snippet,
                        }
                    )
                    break
    pd.DataFrame(out).to_csv(
        REPORT / "halt_checks.csv", index=False, encoding="utf-8-sig"
    )
    print(f"issuer_dates={len(jobs)} errors={len(errors)} matches={len(out)}")
    for error in errors:
        print(error)
    return bool(errors)


if __name__ == "__main__":
    raise SystemExit(main())
