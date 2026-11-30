"""Compare Eastmoney's schedule with dated Sina HTML disclosures visible on the bond page."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin

import pandas as pd
import requests
from bs4 import BeautifulSoup
from structured_bonds import ROOT, bonds, write

REPORT = Path("reports/public_sources")
DATE = r"(20\d{2})年(\d{1,2})月(\d{1,2})日"


def page(url, params=None):
    r = requests.get(url, params=params, timeout=10)
    r.raise_for_status()
    return BeautifulSoup(r.content, "html.parser")


def terms(body):
    body = re.sub(r"\s+", "", body).replace(",", "，").replace(":", "：")
    amount = r"(1\d{2}(?:\.\d+)?)元"
    head = body[:1600]
    gross = re.findall(
        r"(?:赎回价格|赎回价|兑付本息金额)(?:为|：)?(?:人民币)?" + amount, head
    )
    explicit = re.findall(amount + r"(?:人民币)?(?:/张)?[（(]税前", body)
    # The first headline price is the offer. Subsequent paragraphs may also
    # quote net prices for natural persons, QFII and corporate holders.
    gross = explicit or gross[:1]
    net = re.findall(
        r"实际(?:赎回|派发)(?:价(?:格)?|金额)(?:为|：)?(?:人民币)?"
        + amount
        + r"(?:/张)?[（(](?:扣税后|税后)[)）]",
        body,
    )
    for paragraph in re.split(r"[。；;]", body):
        if ("个人" in paragraph or "20%" in paragraph) and not re.search(
            "QFII|境外|非居民", paragraph
        ):
            net += re.findall(
                r"扣税后[^。；]{0,36}?实际(?:每张)?(?:赎回|派发)(?:价(?:格)?|金额)(?:为|：)?(?:人民币)?"
                + amount,
                paragraph,
            )

    def dates(label):
        return sorted(
            {
                f"{int(y):04}-{int(m):02}-{int(d):02}"
                for y, m, d in re.findall(label + r"(?:为|：)?" + DATE, body)
            }
        )

    return {
        "gross": sorted(set(gross)),
        "personal_net_candidates": sorted(set(net)),
        "register": dates("(?:赎回登记日|兑付登记日)"),
        "payment": dates("(?:投资者赎回款到账日|赎回款发放日|兑付资金发放日)"),
    }


def archive(row, issuer, directory=None):
    code, notice = row.ts_code, row.em_notice
    out = (
        (ROOT / "sina_issuer_terms" / (code + ".json"))
        if directory is None
        else directory / code / (notice + ".json")
    )
    if out.exists():
        return
    number = code.split(".")[0]
    url = "https://vip.stock.finance.sina.com.cn/corp/view/vCB_BulletinGather.php"
    matches = []
    soup = page(url, {"stock_str": issuer, "gg_date": notice})
    links = soup.select("a[href*=AllBulletinDetail]")
    if not soup.select_one("#body_form_date"):
        raise ValueError("缺少公告查询结果")
    candidates = []
    for a in links:
        date = a.find_parent("tr").select("td")[-1].get_text(strip=True)
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            raise ValueError("公告日期解析失败")
        title = a.get("title", a.get_text(strip=True))
        if date != notice:
            raise ValueError("返回公告超出查询日期")
        if re.search("赎回|兑付", title) and not re.search(
            "意见|律师|核查|债务融资|议案|独立董事|不提前", title
        ):
            candidates.append(
                (date, title, urljoin(url, a["href"]).replace("http://", "https://", 1))
            )
    for date, title, detail in sorted(candidates)[:3]:
        content = page(detail)
        node = content.select_one("#content")
        if node is None or date not in content.select_one("#allbulletin").get_text():
            raise ValueError("正文日期缺失")
        body = node.get_text(strip=True)
        if number not in body and row.name not in body:
            continue
        matches.append(
            {
                "date": date,
                "title": title,
                "url": detail,
                "body": body,
                "fields": terms(body),
            }
        )
        if matches[-1]["fields"]["register"] and matches[-1]["fields"]["gross"]:
            break
    write(
        out,
        {
            "ts_code": code,
            "notice": notice,
            "source": url,
            "stock_str": issuer,
            "scope": "dated issuer search first page",
            "items": matches,
        },
    )


def main():
    exits = pd.read_csv(REPORT / "exits.csv", dtype=str)
    rows = list(exits.dropna(subset=["em_notice"]).itertuples())
    issuers = bonds().set_index("ts_code").stk_code.str[:6].to_dict()

    def fetch(row):
        try:
            archive(row, issuers[row.ts_code])
        except (requests.RequestException, ValueError) as exc:
            return f"{row.ts_code} {exc}"

    with ThreadPoolExecutor(3) as pool:
        errors = [e for e in pool.map(fetch, rows) if e]
    checks = []
    for r in rows:
        path = ROOT / "sina_issuer_terms" / (r.ts_code + ".json")
        if not path.exists():
            continue
        for item in json.loads(path.read_text(encoding="utf8"))["items"]:
            fields = terms(item["body"])
            gross = {float(v) for v in fields["gross"]}
            checks.append(
                {
                    "ts_code": r.ts_code,
                    "em_notice": r.em_notice,
                    "ann_date": item["date"],
                    "title": item["title"],
                    "sina_url": item["url"],
                    "em_gross": r.em_price,
                    "html_gross": "|".join(fields["gross"]),
                    "gross_agrees": gross == {float(r.em_price)}
                    if pd.notna(r.em_price)
                    else False,
                    "em_register": r.em_record,
                    "html_register": "|".join(fields["register"]),
                    "register_agrees": fields["register"] == [r.em_record],
                    "em_execute": r.em_execute,
                    "html_payment": "|".join(fields["payment"]),
                    "html_net_candidates": "|".join(fields["personal_net_candidates"]),
                }
            )
    pd.DataFrame(checks).to_csv(
        REPORT / "redemption_terms.csv", index=False, encoding="utf-8-sig"
    )
    print(f"requested={len(rows)} errors={len(errors)} notice_matches={len(checks)}")
    for e in errors:
        print(e)
    return bool(errors)


if __name__ == "__main__":
    raise SystemExit(main())
