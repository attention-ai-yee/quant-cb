"""Reconcile local development archives. Run from the repository root."""

import json
import re
import unicodedata
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import duckdb
import pandas as pd
from structured_bonds import ROOT, bonds

from quant_cb.announcements import COLUMNS
from quant_cb.config import load

OUT = Path("reports/public_sources")
EVENT = re.compile(r"赎回|停牌|复牌|停止交易|终止上市|暂停上市|摘牌|到期兑付")
UNRELATED = re.compile(
    r"理财|现金管理|募集资金|基金份额|资产管理计划|结构性存款|优先股"
)
CHINA = timezone(timedelta(hours=8))


def title_key(title, issuer_name):
    title = unicodedata.normalize("NFKC", title)
    title = re.sub(r"^[^:]{1,15}:", "", title)
    title = re.sub(r"\(\d{4}[-/]\d{1,2}[-/]\d{1,2}\)$", "", title)
    if issuer_name and title.startswith(issuer_name):
        title = title[len(issuer_name) :]
    return re.sub(r"[\W_]", "", title).lower()


def event_kind(title):
    if UNRELATED.search(title) or not EVENT.search(title):
        return ""
    if re.search(
        r"意见|议案|受托管理|律师|补充|更正|修订|前次|届满|期满|期限|到期后", title
    ):
        return "相关文件待复核"
    if re.search(
        r"暂不(提前)?赎回|不提前赎回|不行使.{0,15}赎回权", title
    ) and not re.search("届满|到期|预计|可能|提议|建议|承诺期", title):
        return "公告不强赎"
    if re.search("盘中临时停牌|盘中临停", title):
        return "盘中临停"
    if re.search("暂停转股|停止转股", title) and not re.search(
        "停止交易|停牌|摘牌", title
    ):
        return "转股事项"
    if re.search("停牌|复牌|停止交易|终止上市|暂停上市|摘牌", title):
        return "交易状态公告"
    if re.search("到期兑付|到期赎回", title):
        return "到期公告待复核"
    return "赎回公告待复核"


def items(path):
    return json.loads(path.read_text(encoding="utf8"))["items"]


def reconcile():
    cfg = load()
    lo, hi = str(cfg.backtest.data_start), str(cfg.backtest.dev_end)
    pool = bonds().set_index("ts_code")
    issuer_bonds = defaultdict(list)
    for code, r in pool.iterrows():
        issuer_bonds[r.stk_code[:6]].append((code, r))
    cn = {}
    by_issuer = defaultdict(set)
    paths = sorted((ROOT / "index").glob("*/*.json"))
    for path in paths:
        for row in items(path):
            day = datetime.fromtimestamp(row["time"] / 1000, CHINA).date().isoformat()
            if day > hi or not event_kind(row["title"]):
                continue
            key = (row["issuer"], row["id"])
            if key not in cn:
                cn[key] = (day, row)
                by_issuer[row["issuer"], day].add(key)

    matched = set()
    notices = []
    last = {}
    with duckdb.connect("data/quant_cb.duckdb", read_only=True) as db:
        last = dict(
            db.execute(
                "select ts_code,max(trade_date) from cb_daily where vol>0 and trade_date<=? group by ts_code",
                [hi.replace("-", "")],
            ).fetchall()
        )
        db.register("pool", pool.reset_index())
        gaps = db.execute(
            """with missing as (
            select b.ts_code,c.cal_date,
              count(*) over(partition by b.ts_code order by c.cal_date) seq, coalesce(d.vol,0) volume,
              d.ts_code is null as missing_bar
            from pool b join trade_cal c on c.is_open='1' and c.cal_date between
                greatest(b.list_date,?) and least(coalesce(b.delist_date,'99999999'),?)
            left join cb_daily d on d.ts_code=b.ts_code and d.trade_date=c.cal_date),
            grouped as (select *,seq-row_number() over(partition by ts_code order by cal_date) grp
                        from missing where volume=0)
            select ts_code,min(cal_date) first_session,max(cal_date) last_session,count(*) sessions,
                   sum(cast(missing_bar as integer)) missing_bars from grouped group by ts_code,grp order by ts_code,first_session""",
            [lo.replace("-", ""), hi.replace("-", "")],
        ).df()
    em_dir = ROOT / "em_bonds" / hi
    for code, r in pool.iterrows():
        path = em_dir / (code + ".json")
        if not path.exists():
            continue
        issuer = r.stk_code[:6]
        for a in items(path):
            day, title = a["notice_date"][:10], a["title"]
            kind = event_kind(title)
            if not kind or (
                pd.notna(r.delist_date) and day.replace("-", "") > r.delist_date
            ):
                continue
            candidates = []
            for identifier in by_issuer[issuer, day] | by_issuer[code[:6], day]:
                _, b = cn[identifier]
                left, right = (title_key(t, b["name"]) for t in (title, b["title"]))
                if left == right or (
                    len(right) >= 8
                    and right.startswith("关于")
                    and left.endswith(right)
                ):
                    candidates.append(identifier)
            live = [
                s
                for s, other in issuer_bonds[issuer]
                if other.list_date <= day.replace("-", "")
                and (
                    pd.isna(other.delist_date)
                    or day.replace("-", "") <= other.delist_date
                )
            ]
            unique = len(candidates) == 1
            b = cn[candidates[0]][1] if unique else None
            named = unique and (
                r.bond_short_name in b["title"]
                or code[:6] in b["title"]
                or b["issuer"] == code[:6]
            )
            paired = unique and (named or live == [code])
            if paired:
                matched.add(candidates[0])
            notices.append(
                {
                    "ts_code": code,
                    "ann_date": day,
                    "kind": kind,
                    "title": title,
                    "status": "双平台同一公告" if paired else "未唯一配对",
                    "columns": "|".join(c["column_name"] for c in a["columns"]),
                    "em_url": f"https://data.eastmoney.com/notices/detail/{code[:6]}/{a['art_code']}.html",
                    "cn_url": "https://static.cninfo.com.cn/" + b["path"]
                    if paired
                    else "",
                }
            )
    OUT.mkdir(parents=True, exist_ok=True)
    frame = pd.DataFrame(notices).sort_values(["ts_code", "ann_date", "title"])
    frame.to_csv(OUT / "notices.csv", index=False, encoding="utf-8-sig")
    singles = [
        {
            "issuer": k[0],
            "ann_date": day,
            "title": b["title"],
            "cn_url": "https://static.cninfo.com.cn/" + b["path"],
        }
        for k, (day, b) in sorted(cn.items())
        if k not in matched
        and k[0] in issuer_bonds
        and re.search("转债|可转换|可转债", b["title"])
    ]
    pd.DataFrame(singles).to_csv(
        OUT / "cn_unpaired.csv", index=False, encoding="utf-8-sig"
    )
    jsl = {a["bond_id"]: a for a in items(ROOT / "jsl_dev_delist.json")}
    em = {a["SECUCODE"]: a for a in items(ROOT / "em_redemptions.json")}
    exits = []
    for code, r in pool[
        pool.delist_date.between(lo.replace("-", ""), hi.replace("-", ""))
    ].iterrows():
        j = jsl.get(code[:6], {})
        e = em.get(code, {})
        trade = last.get(code, "")
        jday = (j.get("delist_dt") or "").replace("-", "")
        eday = (e.get("DELIST_DATE") or "")[:10].replace("-", "")
        exits.append(
            {
                "ts_code": code,
                "name": r.bond_short_name,
                "ts_last_trade": trade,
                "jsl_date": jday,
                "jsl_reason": j.get("delist_notes"),
                "last_trade_agrees": bool(trade and trade == jday),
                "ts_delist": r.delist_date,
                "em_delist": eday,
                "delist_agrees": bool(eday and eday == r.delist_date),
                "em_notice": (e.get("NOTICE_DATE_SH") or "")[:10],
                "em_record": (e.get("RECORD_DATE_SH") or "")[:10],
                "em_execute": (e.get("EXECUTE_START_DATESH") or "")[:10],
                "em_price": e.get("EXECUTE_PRICE_SH"),
            }
        )
    exits = pd.DataFrame(exits)
    exits.to_csv(OUT / "exits.csv", index=False, encoding="utf-8-sig")
    partial = confirmed_events(frame, exits)
    for table in partial.table.unique():
        partial.loc[
            partial.table.eq(table), COLUMNS[table] + ["source_url", "second_url"]
        ].to_csv(OUT / f"partial_{table}.csv", index=False, encoding="utf-8-sig")
    gaps.to_csv(OUT / "no_trade_intervals.csv", index=False)
    summary = {
        "bonds": len(pool),
        "em_archived": sum((em_dir / (c + ".json")).exists() for c in pool.index),
        "cn_windows": {
            k.name: len(list(k.glob("*.json")))
            for k in sorted((ROOT / "index").iterdir())
        },
        "notices": len(frame),
        "paired": int((frame.status == "双平台同一公告").sum()),
        "cn_unpaired": len(singles),
        "exits": len(exits),
        "last_trade_agrees": int(exits.last_trade_agrees.sum()),
        "delist_agrees": int(exits.delist_agrees.sum()),
        "no_trade_intervals": len(gaps),
        "no_trade_sessions": int(gaps.sessions.sum()),
        "partial": partial.table.value_counts().to_dict(),
    }
    (OUT / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf8"
    )
    print(json.dumps(summary, ensure_ascii=False))


def confirmed_events(notices, exits):
    """Export positive facts only. No rows or dates confer coverage."""
    reviewed = pd.read_csv("config/reviewed_events.csv", dtype=str)
    paired = notices[notices.status.eq("双平台同一公告")].copy()
    records = []
    for (code, day), group in paired.groupby(["ts_code", "ann_date"]):
        negative = group[
            (group.kind == "公告不强赎") & group.title.str.endswith("公告")
        ]
        advisers = group[
            group.title.str.contains("核查意见|法律意见|独立意见")
            & group.title.str.contains("不提前赎回|不行使.{0,15}赎回权")
        ]
        if len(negative) and len(advisers):
            records.append(
                {
                    "table": "cb_call",
                    "ts_code": code,
                    "ann_date": day.replace("-", ""),
                    "is_call": "公告不强赎",
                    "source_url": negative.iloc[0].cn_url,
                    "second_url": advisers.iloc[0].em_url,
                }
            )
    implementations = paired.merge(exits, on="ts_code")
    implementations = implementations[
        implementations.jsl_reason.eq("强赎")
        & implementations.ann_date.eq(implementations.em_notice)
        & implementations.title.str.contains("赎回实施|实施赎回|赎回及摘牌|赎回暨摘牌")
        & ~implementations.title.str.contains(
            "可能|预计|不提前|暂不|结果|意见|议案|风险|更正|取消|回售|到期"
        )
    ]
    for r in implementations.drop_duplicates(["ts_code", "ann_date"]).itertuples():
        records.append(
            {
                "table": "cb_call",
                "ts_code": r.ts_code,
                "ann_date": r.ann_date.replace("-", ""),
                "is_call": "公告实施强赎",
                "source_url": r.cn_url,
                "second_url": f"https://data.eastmoney.com/kzz/detail/{r.ts_code[:6]}.html",
            }
        )
    terms = []
    cash_file = OUT / "redemption_terms.csv"
    if cash_file.exists():
        cash = pd.read_csv(cash_file, dtype={"html_net_candidates": str}).merge(
            exits[["ts_code", "jsl_reason"]], on="ts_code"
        )
        for r in cash[cash.gross_agrees & cash.register_agrees].itertuples():
            if r.jsl_reason == "到期" and "到期" in r.title:
                state = "公告到期赎回"
            elif (
                r.jsl_reason == "强赎"
                and "赎回" in r.title
                and not re.search("可能|预计|不提前|结果|到期", r.title)
            ):
                state = "公告实施强赎"
            else:
                continue
            net = None
            if pd.notna(r.html_net_candidates) and re.fullmatch(
                r"1\d{2}(?:\.\d{1,3})?", r.html_net_candidates
            ):
                # Compare the explicit personal settlement with the independently
                # sourced gross price and the strategy's personal interest tax.
                expected = 100 + (Decimal(str(r.em_gross)) - 100) * (
                    1 - Decimal(str(load().execution.coupon_tax_rate))
                )
                value = Decimal(r.html_net_candidates)
                if expected.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == value:
                    net = str(value)
            terms.append(
                {
                    "table": "cb_call",
                    "ts_code": r.ts_code,
                    "ann_date": r.ann_date.replace("-", ""),
                    "is_call": state,
                    "call_date": r.html_payment.replace("-", "")
                    if isinstance(r.html_payment, str)
                    and r.html_payment == r.em_execute
                    else None,
                    "call_price_tax": net,
                    "source_url": r.sina_url,
                    "second_url": f"https://data.eastmoney.com/kzz/detail/{r.ts_code[:6]}.html",
                }
            )
    halts = []
    halt_file = OUT / "halt_checks.csv"
    if halt_file.exists():
        matches = pd.read_csv(halt_file, dtype=str)
        for _, group in matches.groupby(["ts_code", "first_session", "last_session"]):
            both = {"suspend", "resume"}.issubset(group.action)
            for row in group.itertuples():
                if (both and row.action in {"suspend", "resume"}) or (
                    row.action == "stop" and row.terminal == "True"
                ):
                    halts.append(
                        {
                            "table": "bond_halt",
                            "ts_code": row.ts_code,
                            "ann_date": row.ann_date,
                            "event_date": row.event_date,
                            "action": row.action,
                            "source_url": row.source_url,
                            "second_url": row.second_url,
                        }
                    )
    combined = pd.concat(
        [reviewed, pd.DataFrame(terms), pd.DataFrame(records), pd.DataFrame(halts)],
        ignore_index=True,
    )
    return combined.drop_duplicates(
        ["table", "ts_code", "ann_date", "is_call", "event_date"], keep="first"
    )


if __name__ == "__main__":
    reconcile()
