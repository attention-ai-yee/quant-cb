"""Build a sanitized, static snapshot from the verified, active paper ledgers."""

import argparse
import math
from collections import defaultdict
from pathlib import Path

import pandas as pd

from forward_cb.state import active_state
from quant_cb.config import load
from quant_cb.strategy import event_reasons
from research_forward.books import (
    ACCOUNTS,
    Books,
    independent_output,
    read,
    records,
    sha,
)
from server.alerts import statement

from .pulse import publish, snapshot


def number(value):
    return float(value) if pd.notna(value) and math.isfinite(float(value)) else None


def inventory(prior, account, unit):
    """Weighted average bought cost includes buy fees. A disposal removes its share of cost."""
    for fill in account["fills"]:
        code = fill["code"]
        old, cash = prior.get(code, (0, 0.0))
        count = fill["lots"]
        if fill["side"] == "buy":
            prior[code] = (old + count, cash + fill["amount"] + fill["fee"])
        elif count > old:
            raise ValueError(f"{code} 卖出手数超过库存")
        elif count == old:
            del prior[code]
        else:
            prior[code] = (old - count, cash * (old - count) / old)
    for flow in account["flows"]:
        if flow["kind"] != "票息":
            prior.pop(flow["code"], None)
    if {c: v[0] for c, v in prior.items()} != {
        v["code"]: v["lots"] for v in account["positions"]
    }:
        raise ValueError("成本台账与收盘持仓不符")
    for h in account["positions"]:
        lots, cost = prior[h["code"]]
        h.update(
            cost=cost / (unit * lots),
            floating=h["value"] - cost,
            weight=h["value"] / account["nav"],
        )


def risk(row, cfg):
    flags = []
    if triggers := event_reasons(row, cfg):
        flags.append(statement.explain(triggers))
    if row.f11_new_only:
        flags.append("禁止新买")
    if not row.vol > 0:
        flags.append("无成交")
    if (
        not cfg.universe.price_min <= row.close <= cfg.universe.price_max
        and row.vol > 0
    ):
        flags.append("价格超出范围")
    if pd.isna(row.rating):
        flags.append("评级未知")
    if pd.isna(row.remain_yi):
        flags.append("余额未知")
    return {
        "industry": row.industry if pd.notna(row.industry) else "未分类",
        "rating": row.rating if pd.notna(row.rating) else "未知",
        "premium": number(row.premium),
        "call": row.call_status if pd.notna(row.call_status) else None,
        "remaining": number(row.remain_yi),
        "years": number(row.years_left),
        "flags": flags,
    }


def model_view(books, d):
    folder = books.folder(d)
    ranks = read(folder / "feature-ranks.json")
    reject, total = books.filter(d)
    scores = {
        r["code"]: float(r["prediction"]) for r in records(folder / "model_scores.csv")
    }
    panel = books.panel(d, ["name", "close", "premium", "industry"])
    result = []
    for code in sorted(ranks, key=lambda k: (-scores[k], k)):
        r = panel.loc[code]
        result.append(
            {
                "code": code,
                "name": str(r["name"]),
                "score": scores[code],
                "rejected": code in reject,
                "close": number(r.close),
                "premium": number(r.premium),
                "industry": str(r.industry) if pd.notna(r.industry) else "未分类",
            }
        )
    return {
        "day": d,
        "eligible": total,
        "rejected": len(reject),
        "scores": result,
        "quality": [
            {
                "feature": q["feature"],
                "missing": q["missing_count"],
                "share": q["missing_share"],
            }
            for q in read(folder / "feature-quality.json")
        ],
    }


def comparisons(books, root):
    rows = []
    for month in sorted({d[:7] for d in books.days}):
        day = max(d for d in books.days if d.startswith(month))
        target = root / books.revision / month / day
        meta = read(target / "manifest.json")
        path = target / "comparisons.csv"
        if (
            meta["revision"] != books.revision
            or meta["through"] != day
            or meta["source_sha256"] != books.fingerprint(day)
            or sha(path) != meta["files"][path.name]
        ):
            raise ValueError("归因来源与当前账本不一致")
        for row in records(path):
            rows.append(
                dict(
                    month=month,
                    through=day,
                    complete=meta["month_end"],
                    candidate=row["candidate"],
                    **{
                        k: float(row[k]) if row[k] else None
                        for k in (
                            "overlap",
                            "difference",
                            "cost_difference",
                            "net_yuan_difference",
                            "avoided_loss",
                            "missed_profit",
                            "substitutes",
                            "shared",
                            "other",
                        )
                    },
                )
            )
    return rows


def export(canonical, audit, attribution):
    books = Books(canonical)
    through = books.days[-1]
    if (
        audit["revision"]["id"] != books.revision
        or [d["day"] for d in audit["days"]] != books.days
        or audit["accounts"] != len(books.days) * len(ACCOUNTS)
        or audit["checks"] != audit["accounts"]
    ):
        raise ValueError("仅显示当前版本通过核验的交易日")
    cfg = load()
    cost = defaultdict(dict)
    series = {a: [] for a in ACCOUNTS}
    history = []
    previous, orders, qty = None, None, {}
    effective = books.days[0]
    for day, proof in zip(books.days, audit["days"], strict=True):
        folder = books.folder(day)
        if (
            proof["ledger_sha256"] != books.inputs[day]["meta"]
            or proof["pit_sha256"] != books.inputs[day]["pit"]
            or proof["checks"] != len(ACCOUNTS)
        ):
            raise ValueError(f"{day} 运行核验与账本不匹配")
        accounts = pd.read_csv(folder / "accounts.csv").set_index(
            "account", verify_integrity=True
        )
        panel = books.panel(day)
        daily = statement.build(
            folder, accounts, previous, orders, qty, panel, proof["outcomes"]
        )
        if books.meta[day]["month_end"]:
            effective = day
        qty = {}
        for a, r in daily.items():
            if a.startswith("C"):
                inventory(cost[a], r, cfg.execution.lot_bonds)
                for h in r["positions"]:
                    qty[a, h["code"]] = h["lots"]
                    if day == through:
                        h.update(risk(panel.loc[h["code"]], cfg))
                for field in ("fills", "missed", "flows"):
                    for t in r[field]:
                        history.append(dict(t, day=day, account=a, type=field))
            series[a].append([r["nav"], r["cash"], r["drawdown"]])
        previous = accounts
        orders = pd.read_csv(folder / "orders.csv")
    final = books.folder(through)
    peers = pd.read_csv(final / "random.csv")
    for a, r in daily.items():
        if a.startswith("C"):
            kind, capital = statement.account_parts(a)
            freq = "weekly" if kind == "C1-W" else "monthly"
            ref = peers.loc[peers.capital.eq(capital) & peers.frequency.eq(freq)]
            if len(ref) != 1000 or ref.seed.nunique() != 1000:
                raise ValueError("随机对照数量不正确")
            r["percentile"] = float(100 * ref.nav.le(r["nav"]).mean())
    batch = books.state / "forward-inputs" / through
    manifest = read(batch / "manifest.json")
    cal = batch / "announced_calendar.parquet"
    if sha(cal) != manifest["files"][cal.name]:
        raise ValueError("交易日历凭证错误")
    calendar = pd.read_parquet(cal)
    next_open = sorted(
        str(pd.Timestamp(d).date())
        for d in calendar.loc[calendar.is_open.astype(str).eq("1"), "cal_date"].astype(
            str
        )
        if d > through.replace("-", "")
    )
    available = [
        d for d in books.days if (books.folder(d) / "feature-ranks.json").is_file()
    ]
    views = [model_view(books, d) for d in dict.fromkeys([available[-1], effective])]
    ic = [
        {
            "day": r["day"],
            "value": float(r["rank_ic"]) if r["rank_ic"] else None,
            "signal": r["signal"],
            "pairs": int(r["pairs"]),
        }
        for r in records(final / "weekly_ic.csv")
        if r["horizon"] == "1"
    ]
    last = audit["days"][-1]
    quality = {
        k: last[k]
        for k in (
            "random",
            "eligible",
            "pending",
            "estimated",
            "unresolved_delist",
            "f4_unknown",
            "f4_review",
        )
    }
    quality.update(
        checks=audit["checks"],
        accounts=audit["accounts"],
        inputs=audit["inputs"],
        b1=audit["b1"],
        fills=audit["fills"],
        fallbacks=sum(v.get("source") != "unavailable" for v in last["fallback"]),
        stockReserve=any(v.get("source") == "equity-reserve" for v in last["fallback"]),
        audit=audit["at"],
    )
    data = {
        "version": 1,
        "revision": books.revision,
        "through": through,
        "days": books.days,
        "series": series,
        "accounts": daily,
        "next": next_open[0] if next_open else None,
        "activity": history,
        "models": views,
        "signal": effective,
        "ic": ic,
        "quality": quality,
        "comparisons": comparisons(books, attribution),
        "source": books.fingerprint(through),
        "lot": cfg.execution.lot_bonds,
    }
    if active_state(canonical) != books.state:
        raise ValueError("核验期间活动版本已变更")
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, default=Path("/var/lib"))
    parser.add_argument("--output", type=Path, default=Path("/var/lib/quant-cb-board"))
    parser.add_argument("--audit", type=Path)
    args = parser.parse_args()
    root = args.base / "quant-cb"
    output = independent_output(root, args.output)
    observations = args.base / "quant-cb-observations"
    audit = read(args.audit or observations / "status.json")
    doc = export(root, audit, observations / "attribution")
    pulse = snapshot(args.base)
    if (pulse["revision"], pulse["through"]) != (doc["revision"], doc["through"]):
        raise ValueError("活动账本已更新，放弃旧快照")
    publish(output / "snapshot.json", doc)
    publish(output / "health.json", pulse)
    print(
        f"{doc['through']} board: {len(doc['days'])} sessions, {len(doc['accounts'])} accounts"
    )


if __name__ == "__main__":
    main()
