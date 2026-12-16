"""Post-close indicators from sealed holdings. Never feed these into the execution engine."""

import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import groupby

# These thresholds belong only to the notification and presentation layer.
PRICE_FLOOR = Decimal(90)
LOSS_FRACTION = Decimal("0.10")
LOW = "收盘价低于 90 元"
LOSS = "单券亏损达到 10%"


@dataclass
class Basis:
    lots: int = 0
    cost: Decimal = Decimal(0)
    income: Decimal = Decimal(0)
    last: str | None = None
    low: str | None = None
    loss: str | None = None

    def observe(self, day, quote, unit, mark):
        if (
            quote is None
            or not math.isfinite(quote.vol)
            or not quote.vol > 0
            or not math.isfinite(quote.close)
            or not quote.close > 0
            or getattr(quote, "after_delist", False)
        ):
            return
        if not math.isclose(quote.close, mark, abs_tol=1e-8, rel_tol=0):
            raise ValueError("预警价格与封存持仓不符")
        close = Decimal(str(quote.close))
        adjusted = close * unit * self.lots + self.income
        self.last = day
        self.low = (self.low or day) if close < PRICE_FLOOR else None
        self.loss = (
            (self.loss or day) if adjusted <= self.cost * (1 - LOSS_FRACTION) else None
        )

    def display(self, day, mark, unit):
        current = self.last == day
        pnl = Decimal(str(mark)) * unit * self.lots + self.income - self.cost
        return {
            "asOf": self.last,
            "lowSince": self.low,
            "lossSince": self.loss,
            "income": float(self.income),
            "net": float(pnl) if current else None,
            "rate": float(pnl / self.cost) if current else None,
        }


def inventory(prior, account, unit, *, day=None, panel=None):
    """Roll owned lots and their cost/interest only. Cash flows never change the book."""
    # The recorded coupon goes to the holders at the previous close. Attribute before
    # opening fills so a buyer on payment day does not inherit the seller's interest.
    for flow in account["flows"]:
        if flow["kind"] == "票息" and flow["code"] in prior:
            credit = Decimal(str(flow.get("amount", 0)))
            if not credit.is_finite() or credit < 0:
                raise ValueError("票息金额异常")
            prior[flow["code"]].income += credit
    for fill in account["fills"]:
        code, n = fill["code"], fill["lots"]
        if n <= 0 or int(n) != n:
            raise ValueError("持仓手数不正确")
        if fill["side"] == "buy":
            item = prior.setdefault(code, Basis())
            item.cost += Decimal(str(fill["amount"])) + Decimal(str(fill["fee"]))
            item.lots += n
        elif fill["side"] == "sell":
            if code not in prior or prior[code].lots < n:
                raise ValueError(f"{code} 卖出手数超过库存")
            item = prior[code]
            if n == item.lots:
                del prior[code]
            else:
                item.cost = item.cost * (item.lots - n) / item.lots
                item.income = item.income * (item.lots - n) / item.lots
                item.lots -= n
        else:
            raise ValueError("未识别的成交方向")
    for flow in account["flows"]:
        if flow["kind"] != "票息":
            prior.pop(flow["code"], None)
    positions = account["positions"]
    if len(prior) != len(positions) or {c: v.lots for c, v in prior.items()} != {
        h["code"]: h["lots"] for h in positions
    }:
        raise ValueError("成本台账与收盘持仓不符")
    for h in positions:
        info = prior[h["code"]]
        if not info.cost.is_finite() or info.cost <= 0:
            raise ValueError("持仓成本异常")
        h.update(
            cost=float(info.cost / (unit * info.lots)),
            floating=h["value"] - float(info.cost),
            weight=h["value"] / account["nav"],
        )
        if day is not None:
            row = panel.get(h["code"])
            info.observe(day, row, unit, h["mark"])
            h["watch"] = info.display(day, h["mark"], unit)


def labels(watch):
    return [
        title
        for field, title in (("lowSince", LOW), ("lossSince", LOSS))
        if watch[field]
    ]


def breaches(day, accounts, *, initial=False):
    rows = []
    for account, data in accounts.items():
        if not account.startswith("C"):
            continue
        for position in data["positions"]:
            w = position["watch"]
            if w["asOf"] != day or not labels(w):
                continue
            if not initial and day not in (w["lowSince"], w["lossSince"]):
                continue
            rows.append(
                dict(
                    account=account,
                    **{
                        k: position[k]
                        for k in ("code", "name", "mark", "lots", "cost", "watch")
                    },
                )
            )
    return sorted(rows, key=lambda r: (r["code"], r["account"]))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def content_hash(data):
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def write_events(folder, books, events, publish):
    """Freeze only due alerts. The first snapshot reports current, not past, breaches."""
    first = folder / "start.json"
    if not first.exists():
        publish(first, {"since": books.days[-1]})
    since = json.loads(first.read_text(encoding="utf8"))["since"]
    if since not in books.days:
        raise ValueError("预警基期缺少封存日账")
    for day, entries in events.items():
        if (
            not entries
            or day < since
            or (day != since and books.meta[day].get("correction"))
        ):
            continue
        target = folder / books.revision / (day + ".json")
        record = {
            "day": day,
            "revision": books.revision,
            "initial": day == since,
            "ledger": books.inputs[day]["meta"],
            "pit": books.inputs[day]["pit"],
            "entries": entries,
        }
        record["sha256"] = content_hash(record)
        if not target.exists():
            publish(target, record)
        elif json.loads(target.read_text(encoding="utf8")) != record:
            raise ValueError(f"{day} 预警记录不一致，保留原件待复核")


def render(path, state, revision, link=""):
    """Only read a dated receipt for the active ledger. Never mix a reminder with orders."""
    data = json.loads(path.read_text(encoding="utf8"))
    fingerprint = data.pop("sha256", None)
    if content_hash(data) != fingerprint:
        raise ValueError("预警内容摘要错误")
    day = path.stem
    date.fromisoformat(day)
    if (
        data["day"] != day
        or data["revision"] != revision
        or not data["entries"]
        or data["ledger"] != digest(state / "forward-v1/days" / day / "meta.json")
        or data["pit"] != digest(state / "forward-pit" / (day + ".parquet"))
    ):
        raise ValueError("预警凭证与活动账本不符")
    rows = data["entries"]
    count = len({r["code"] for r in rows})
    title = "当前命中" if data["initial"] else "新增触发"
    lines = [
        f"【转债模拟 · 单券预警】{day} 收盘",
        f"{title} {count} 只转债，涉及 {len({r['account'] for r in rows})} 个账户。仅提醒，不触发买卖。",
    ]
    for code, items in groupby(rows, key=lambda r: r["code"]):
        items = list(items)
        first = items[0]
        block = [f"\n{first['name']} {code}　收盘 {first['mark']:.3f} 元"]
        groups = {}
        for item in items:
            w = item["watch"]
            if (
                w["asOf"] != day
                or not labels(w)
                or not math.isclose(first["mark"], item["mark"], abs_tol=1e-9)
            ):
                raise ValueError("预警证据日期或收盘价错误")
            key = (
                item["lots"],
                item["cost"],
                w["net"],
                w["rate"],
                w["income"],
                w["lowSince"],
                w["lossSince"],
            )
            groups.setdefault(key, []).append(item["account"])
        for (lots, price, net, rate, income, low, loss), names in groups.items():
            reasons = []
            for start, text in ((low, LOW), (loss, LOSS)):
                if start:
                    prefix = "新增 · " if not data["initial"] and start == day else ""
                    reasons.append(f"{prefix}{text}（{start} 起）")
            detail = "每个账户 " if len(names) > 1 else ""
            block.append(
                "、".join(names) + f"\n{detail}{lots} 手，含费成本 {price:.4f} 元，"
                f"含息损益 {net:+.2f} 元（{rate:+.2%}）\n" + "、".join(reasons)
            )
        lines.append("\n".join(block))
    lines.append("按剩余持仓核对，含已归属的税后票息。调仓与风险退出仍按签署规则执行。")
    if re.fullmatch(r"https://[a-zA-Z0-9.-]+/quant-cb/", link):
        lines.append("查看风险　" + link + "#risk")
    return lines
