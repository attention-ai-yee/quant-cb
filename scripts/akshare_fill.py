"""Build reproducible partial ledgers from AKShare archives and existing evidence."""

import json
import re
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import parse_qs, urlsplit

import pandas as pd
from akshare_history import CACHE, REPORT
from halt_evidence import STOP, effective
from reconcile_notices import title_key
from redemption_terms import terms
from structured_bonds import ROOT, write

from quant_cb.announcements import COLUMNS
from quant_cb.config import load
from quant_cb.store import TABLES


def status(title, category):
    if not title.endswith(("公告", "提示")) or re.search(
        "意见|议案|提议|建议|修订|更正|补充|届满|期满|前次|回售|募集资金|理财|结果|承诺期|暂缓|不实施|取消|不予|放弃|中止",
        title,
    ):
        return None
    if re.search("不提前赎回|暂不(?:提前)?赎回|不行使.{0,16}赎回权", title):
        if not re.search("是否|拟不|可能|预计|期限|到期|上次", title):
            return "公告不强赎"
        return None
    if (
        re.search("可能|预计|即将", title)
        and re.search("满足|触发", title)
        and "赎回条件" in title
        and "赎回提示性公告" in category
    ):
        return "公告提示强赎"
    if re.search("已经?(?:触发|满足).{0,20}赎回条件", title):
        return "已满足强赎条件"
    if (
        "到期" in title
        and re.search("兑付|赎回", title)
        and not re.search("可能|预计", title)
    ):
        return "公告到期赎回"
    if re.search(
        "决定提前赎回|行使.{0,20}提前赎回权|赎回实施|实施赎回", title
    ) and not re.search("是否|可能|拟|预计|暂不|不行使|不提前", title):
        return "公告实施强赎"
    return None


def archived(kind):
    for path in sorted((CACHE / kind).glob("*.json")):
        obj = json.loads(path.read_text(encoding="utf8"))
        for row in obj["items"]:
            yield obj["query"][1], row


def announcement_id(url):
    return urlsplit(url).path.rsplit("/", 1)[-1].split(".")[0]


def close_asof(timestamp):
    stamp = pd.Timestamp(timestamp)
    if stamp.hour * 3600 + stamp.minute * 60 + stamp.second > 15 * 3600:
        stamp += pd.Timedelta(days=1)
    return stamp.strftime("%Y%m%d")


def labelled_date(body, field):
    """Only accept the named date in this issuer disclosure."""
    body = re.sub(r"\s", "", body)
    matches = re.findall(
        field + r"(?:期)?[为是:：]*(20\d{2})年(\d{1,2})月(\d{1,2})日", body
    )
    dates = {f"{int(y):04}{int(m):02}{int(d):02}" for y, m, d in matches}
    return dates.pop() if len(dates) == 1 else None


def main():
    notices = pd.read_csv(REPORT / "notices.csv", dtype=str).fillna("")
    paired = notices[notices.status.eq("双平台同一公告")]
    by_id = defaultdict(list)
    for n in paired.itertuples():
        by_id[announcement_id(n.cn_url)].append(n)
    records = defaultdict(list)
    reviewed = set()
    skipped = []
    for _, r in archived("disclosure"):
        params = parse_qs(urlsplit(r["url"]).query)
        ident = params["announcementId"][0]
        matches = by_id[ident]
        if ident in reviewed or len({n.ts_code for n in matches}) != 1:
            continue
        reviewed.add(ident)
        n = matches[0]
        day = n.ann_date.replace("-", "")
        if r["day"] != day or params["stockCode"] != [r["issuer"]]:
            continue
        a = status(r["title"], n.columns)
        b = status(title_key(n.title, ""), n.columns)
        if a and a == b:
            records["cb_call"].append(
                {
                    "ts_code": n.ts_code,
                    "ann_date": day,
                    "is_call": a,
                    "signal_asof": close_asof(params["announcementTime"][0]),
                    "source_url": r["url"],
                    "second_url": n.em_url,
                }
            )
    exits = pd.read_csv(REPORT / "exits.csv", dtype=str).set_index("ts_code")
    # The second AKShare adapter returns Eastmoney issuer notices. Join them to
    # the *other* publisher's archived titles, preserving the issuer's actual day.
    secondary = {
        urlsplit(r["url"]).path.rsplit("/", 1)[-1]: r for _, r in archived("issuer")
    }
    needed = {
        announcement_id(n.cn_url): n
        for n in paired.itertuples()
        if urlsplit(n.em_url).path.rsplit("/", 1)[-1] in secondary
        and announcement_id(n.cn_url) not in reviewed
        and len({v.ts_code for v in by_id[announcement_id(n.cn_url)]}) == 1
    }
    candidates = []
    for path in sorted((ROOT / "index").glob("*/*.json")):
        if not needed:
            break
        for cn in json.loads(path.read_text(encoding="utf8"))["items"]:
            n = needed.get(str(cn["id"]))
            if n is None:
                continue
            em = secondary[urlsplit(n.em_url).path.rsplit("/", 1)[-1]]
            if cn["issuer"] != em["issuer"] or em["day"] != n.ann_date.replace("-", ""):
                continue
            needed.pop(str(cn["id"]))
            reviewed.add(str(cn["id"]))
            state = status(cn["title"], n.columns)
            if state and state == status(em["title"], n.columns):
                candidates.append(
                    {
                        "ts_code": n.ts_code,
                        "ann_date": em["day"],
                        "is_call": state,
                        "signal_asof": close_asof(
                            pd.Timestamp(cn["time"], unit="ms", tz="UTC").tz_convert(
                                "Asia/Shanghai"
                            )
                        ),
                        "source_url": n.cn_url,
                        "second_url": em["url"],
                    }
                )
    first = {}
    for r in sorted(candidates, key=lambda x: x["ann_date"]):
        if (
            r["is_call"] in ("公告实施强赎", "公告到期赎回")
            and first.get(r["ts_code"]) == r["is_call"]
        ):
            continue
        first[r["ts_code"]] = r["is_call"]
        records["cb_call"].append(r)
    structured = defaultdict(dict)
    for k in ("dates", "profile"):
        for code, r in archived(k):
            structured[code][r["field"]] = r["day"]
    evidence = []
    price_by_date = {
        (code, r["day"]): Decimal(str(r["price"])) for code, r in archived("terms")
    }
    tax_rate = Decimal(str(load().execution.coupon_tax_rate))
    cash_checks = []
    gaps = pd.read_csv(REPORT / "no_trade_intervals.csv", dtype=str)
    for code, row in exits.iterrows():
        values = structured[code]
        stop = values.get("停止交易日")
        delist = values.get("摘牌日")
        ends = gaps[gaps.ts_code.eq(code) & gaps.first_session.gt(row.ts_last_trade)]
        verified_stop = bool(stop and stop in set(ends.first_session))
        verified_delist = bool(delist and delist == row.ts_delist)
        em = f"https://data.eastmoney.com/kzz/detail/{code[:6]}.html"
        sina = f"https://money.finance.sina.com.cn/bond/info/{code[-2:].lower() + code[:6]}.html"
        evidence.append(
            {
                "ts_code": code,
                "ak_stop": stop,
                "ts_first_nontrading": "|".join(ends.first_session),
                "stop_agrees": verified_stop,
                "ak_delist": delist,
                "ts_delist": row.ts_delist,
                "delist_agrees": verified_delist,
                "ak_payment": values.get("兑付日"),
                "em_url": em,
                "sina_url": sina,
            }
        )
        path = ROOT / "sina_issuer_terms" / (code + ".json")
        if not path.exists():
            continue
        for doc in json.loads(path.read_text(encoding="utf8"))["items"]:
            day = doc["date"].replace("-", "")
            same = paired[paired.ts_code.eq(code) & paired.ann_date.eq(doc["date"])]
            key = title_key(doc["title"], "")
            same = same[
                same.title.map(lambda x: title_key(x, "")).map(
                    lambda x, key=key: (
                        x == key
                        or (key.startswith("关于") and x.endswith(key))
                        or (x.startswith("关于") and key.endswith(x))
                    )
                )
            ]
            urls = set(same.cn_url)
            cn = urls.pop() if len(urls) == 1 else None
            if (
                verified_stop
                and stop >= day
                and (
                    labelled_date(doc["body"], "停止交易日") == stop
                    or labelled_date(doc["body"], "(?:最后交易日|最后一个交易日)")
                    == row.ts_last_trade
                    or effective(doc["body"], row["name"], stop, STOP)
                )
            ):
                records["bond_halt"].append(
                    {
                        "ts_code": code,
                        "ann_date": day,
                        "event_date": stop,
                        "action": "stop",
                        "source_url": doc["url"],
                        "second_url": em,
                    }
                )
            if (
                verified_delist
                and delist >= day
                and (cn or row.em_delist == delist)
                and (
                    labelled_date(doc["body"], "摘牌日") == delist
                    or effective(doc["body"], row["name"], delist, "摘牌")
                )
                and row.jsl_reason in ("强赎", "到期")
                and re.search("赎回|兑付", doc["title"])
            ):
                records["terminal"].append(
                    {
                        "ts_code": code,
                        "ann_date": day,
                        "event_date": delist,
                        "kind": "redemption",
                        "source_url": cn or doc["url"],
                        "second_url": sina if cn else em,
                    }
                )
            cash = labelled_date(
                doc["body"],
                "(?:投资者赎回款到账日|赎回款发放日|兑付资金发放日|兑付资金到账日)",
            )
            if not cash and row.jsl_reason == "到期":
                cash = labelled_date(doc["body"], "资金发放日")
            if not (cn and cash and cash >= day and cash == values.get("兑付日")):
                cash = None
            gross = price_by_date.get((code, day))
            field = terms(doc["body"])
            net = None
            if (
                gross is not None
                and {Decimal(v) for v in field["gross"]} == {gross}
                and len(field["personal_net_candidates"]) == 1
            ):
                quoted = Decimal(field["personal_net_candidates"][0])
                comparable = (100 + (gross - 100) * (1 - tax_rate)).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                if comparable == quoted:
                    net = str(quoted)
            if (cash or net) and row.jsl_reason in ("强赎", "到期"):
                cash_checks.append(
                    {
                        "ts_code": code,
                        "ann_date": day,
                        "issuer_url": cn or doc["url"],
                        "call_date": cash,
                        "date_source": sina if cash else None,
                        "call_price_tax": net,
                        "gross": str(gross) if gross is not None else None,
                        "gross_source": em if net else None,
                    }
                )
                records["cb_call"].append(
                    {
                        "ts_code": code,
                        "ann_date": day,
                        "call_date": cash,
                        "call_price_tax": net,
                        "is_call": "公告到期赎回"
                        if row.jsl_reason == "到期"
                        else "公告实施强赎",
                        "source_url": cn or doc["url"],
                        "second_url": em if net else sina,
                    }
                )
    pd.DataFrame(evidence).to_csv(
        REPORT / "akshare_dates.csv", index=False, encoding="utf-8-sig"
    )
    pd.DataFrame(cash_checks).to_csv(
        REPORT / "akshare_cash_checks.csv", index=False, encoding="utf-8-sig"
    )
    traded = defaultdict(set)
    for code, r in archived("quotes"):
        if r["volume"] > 0:
            traded[code].add(r["day"])
    check = pd.read_csv(REPORT / "halt_checks.csv", dtype=str)
    for r in check[check.action.eq("resume")].itertuples():
        observed = traded[r.ts_code]
        if (
            r.event_date in observed
            and any(day < r.first_session for day in observed)
            and not any(r.first_session <= day <= r.last_session for day in observed)
        ):
            records["bond_halt"].append(
                {
                    "ts_code": r.ts_code,
                    "ann_date": r.ann_date,
                    "event_date": r.event_date,
                    "action": "resume",
                    "source_url": r.source_url,
                    "second_url": r.second_url,
                }
            )
    totals = {}
    for table in ("cb_call", "bond_halt", "terminal"):
        base = pd.read_csv(REPORT / f"partial_{table}.csv", dtype=str).fillna("")
        keys = TABLES[table][1]
        old = {tuple(r[k] for k in keys): r for r in base.to_dict("records")}
        days = (
            {(r.ts_code, r.ann_date): r.is_call for r in base.itertuples()}
            if table == "cb_call"
            else {}
        )
        output = []
        cols = COLUMNS[table] + ["source_url", "second_url"]
        if table == "cb_call":
            cols = cols + ["signal_asof"]
        data = pd.DataFrame(records[table], columns=cols).fillna("")
        if table == "cb_call":
            data["signal_asof"] = data.signal_asof.where(
                data.signal_asof.ne(""), data.ann_date
            )
            known_times = data.groupby(keys).signal_asof.transform("max")
            data["signal_asof"] = known_times
            ambiguous = (
                data.groupby(["ts_code", "signal_asof"]).is_call.transform("nunique")
                > 1
            )
            skipped.extend(data[ambiguous].to_dict("records"))
            data = data[~ambiguous].sort_values(
                ["call_date", "call_price_tax"], ascending=False
            )
        data = data.sort_values("ann_date", kind="stable").drop_duplicates(keys)
        for r in data.to_dict("records"):
            k = tuple(r[x] for x in keys)
            prev = old.get(k)
            if (
                table == "bond_halt"
                and (
                    (base.ts_code == r["ts_code"])
                    & (base.action == r["action"])
                    & (base.event_date == r["event_date"])
                    & (base.ann_date <= r["ann_date"])
                ).any()
            ):
                continue
            if table == "cb_call":
                state = days.get((r["ts_code"], r["signal_asof"]))
                if state and state != r["is_call"]:
                    skipped.append(r)
                    continue
                # Later implementation reminders with blank settlement fields could
                # displace a complete earlier schedule in the as-of join.
                if not prev and r["is_call"] in (
                    "公告实施强赎",
                    "公告到期赎回",
                    "公告提示强赎",
                    "已满足强赎条件",
                ):
                    earlier = base[
                        (base.ts_code == r["ts_code"]) & (base.ann_date < r["ann_date"])
                    ].sort_values("ann_date")
                    if len(earlier) and earlier.iloc[-1].is_call in (
                        "公告实施强赎",
                        "公告到期赎回",
                    ):
                        continue
            if prev and (
                table != "cb_call"
                or not any(
                    r[f] and not prev[f] for f in ("call_date", "call_price_tax")
                )
            ):
                continue
            output.append(r)
        pd.DataFrame(output, columns=data.columns).to_csv(
            REPORT / f"akshare_{table}.csv", index=False, encoding="utf-8-sig"
        )
        totals[table] = len(output)
    pd.DataFrame(
        skipped, columns=COLUMNS["cb_call"] + ["source_url", "second_url"]
    ).to_csv(REPORT / "akshare_conflicts.csv", index=False, encoding="utf-8-sig")
    write(
        REPORT / "akshare_summary.json",
        {
            "compared_exits": len(exits),
            "matched_notices": len(reviewed),
            "stop_date_agreements": sum(r["stop_agrees"] for r in evidence),
            "delist_date_agreements": sum(r["delist_agrees"] for r in evidence),
            "partial_rows": totals,
            "conflicts": len(skipped),
        },
    )
    print((REPORT / "akshare_summary.json").read_text(encoding="utf8"))


if __name__ == "__main__":
    main()
