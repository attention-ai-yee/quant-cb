"""Retrieve dated CNINFO issuer notices for terminal fields without a second source."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import requests
from pypdf import PdfReader
from structured_bonds import write
from window_terminal_sources import ARCHIVE, END, START, same_title


def org_ids():
    path = ARCHIVE / "issuer_ids.json"
    if not path.exists():
        url = "https://www.cninfo.com.cn/new/data/szse_stock.json"
        response = requests.get(url, timeout=15)
        response.raise_for_status()
        write(path, {r["code"]: r["orgId"] for r in response.json()["stockList"]})
    return json.loads(path.read_text(encoding="utf8"))


def find_pdf(row, ids):
    url = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
    issuer = row["issuer"]
    params = {
        "pageNum": 1,
        "pageSize": 30,
        "column": "szse",
        "tabName": "fulltext",
        "seDate": row["day"] + "~" + row["day"],
        "isHLtitle": "false",
    }
    if issuer in ids:
        params["stock"] = issuer + "," + ids[issuer]
    else:
        params["searchkey"] = row["name"]
    found = []
    page = 1
    while True:
        r = requests.post(
            url,
            data={**params, "pageNum": page},
            headers={"Referer": "https://www.cninfo.com.cn/"},
            timeout=9,
        )
        r.raise_for_status()
        resp = r.json()
        for item in resp["announcements"] or []:
            if item["secCode"] == issuer and same_title(
                re.sub("<[^>]+>", "", item["announcementTitle"]), row["title"]
            ):
                found.append(item["adjunctUrl"])
        if found or page * 30 >= resp["totalAnnouncement"]:
            break
        page += 1
    if len(set(found)) != 1:
        raise ValueError("巨潮同日公告无法唯一匹配")
    return "https://static.cninfo.com.cn/" + found[0]


def download(row, ids):
    path = ARCHIVE / "cn" / row["code"] / (row["art"] + ".json")
    if path.exists():
        return json.loads(path.read_text(encoding="utf8"))
    rec = {"art": row["art"], "day": row["day"]}
    try:
        rec["url"] = find_pdf(row, ids)
        r = requests.get(rec["url"], timeout=12)
        r.raise_for_status()
        if not r.content.startswith(b"%PDF"):
            raise ValueError("巨潮响应不含 PDF")
        doc = PdfReader(BytesIO(r.content))
        body = "".join(
            re.sub(r"\s+", "", p.extract_text() or "") for p in doc.pages[:8]
        )
        if len(body) < 100 or (row["code"][:6] not in body and row["name"] not in body):
            raise ValueError("巨潮正文不足以确认证券")
        rec["body"] = body
    except (OSError, ValueError, TypeError, KeyError) as exc:
        rec["error"] = type(exc).__name__ + ": " + str(exc)[:190]
    write(path, rec)
    return rec


def main():
    ids = org_ids()

    def job(path):
        row = json.loads(path.read_text(encoding="utf8"))
        if START <= row["day"] <= END:
            download(row, ids)

    with ThreadPoolExecutor(8) as ex:
        list(ex.map(job, sorted((ARCHIVE / "body").glob("*/*.json"))))


if __name__ == "__main__":
    main()
