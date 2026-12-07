"""Report the first simulated execution from sealed Friday and Monday ledgers."""
import csv
import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

DAY = "2026-12-07"
SIGNAL = "2026-12-04"
ACCOUNTS = [f"{kind}-{capital}k" for kind in ("C1", "C1-W", "C2", "C3") for capital in (20, 40)]


def read(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def unfilled_reason(code, account, events, bars, basic, limit):
    if "signal_unavailable_at_open" in events[account, code]:
        return "信号在开盘时尚未封存"
    if "cash_shortfall" in events[account, code]:
        return "按买入优先级执行时可用现金不足"
    end = str(basic.get(code, {}).get("delist_date") or "")
    if end.isdigit() and end < DAY.replace("-", ""):
        return "已退市"
    if code not in bars:
        return "当日日线无该券行情"
    row = bars[code]
    if not row["vol"] > 0:
        return "当日无有效成交量"
    if not row["open"] > 0:
        return "缺有效开盘价"
    if not row["pre_close"] > 0:
        return "缺有效昨收价"
    if row["open"] >= row["pre_close"] * (1 + limit) - 1e-9:
        return "开盘达到策略涨停买入限制"
    return "账本未记录具体拦截原因，需核查"


def render(root):
    import pandas as pd
    import yaml
    books = root/"forward-v1/days"
    monday, friday = books/DAY, books/SIGNAL
    if read(friday/"holdings.csv"):
        raise ValueError("Expected empty first-signal portfolios")
    previous = read(friday/"orders.csv")
    plans = {(x["account"],x["code"]): Decimal(x["target"]) for x in previous if x["account"] in ACCOUNTS}
    if set(a for a,_ in plans) != set(ACCOUNTS):
        raise ValueError("Missing Friday candidate orders")
    fills = defaultdict(list)
    for x in read(monday/"trades.csv"):
        key = x["account"],x["code"]
        if key[0] in ACCOUNTS:
            if key not in plans or x["side"] != "buy" or x["signal"] != SIGNAL or x["day"] != DAY:
                raise ValueError("Unexpected opening trade")
            fills[key].append((Decimal(x["lots"]),Decimal(x["price"])))
    events = defaultdict(set)
    for x in read(monday/"events.csv"):
        events[x["account"],x["code"]].add(x["reason"])
    ledger = {x["account"]: x for x in read(monday/"accounts.csv")}
    if any(a not in ledger for a in ACCOUNTS):
        raise ValueError("Incomplete candidate accounts")
    data = root/"forward-inputs"/DAY
    bars = pd.read_parquet(data/"cb_daily.parquet").set_index("ts_code").to_dict("index")
    basic = pd.read_parquet(data/"cb_basic.parquet").set_index("ts_code").to_dict("index")
    config = Path("/opt/quant-cb/project/config/strategy_v1.yaml")
    limit = float(yaml.safe_load(config.read_text(encoding="utf8"))["execution"]["price_limit_pct"])
    lines = [f"【可转债模拟成交明细】{DAY} 周一",f"对应 {SIGNAL} 收盘挂单。成交价含模拟滑点，现金为当日收盘余额。"]
    for a in ACCOUNTS:
        bought, missed = [], []
        for (account, code), target in plans.items():
            if account != a:
                continue
            label = f"{basic.get(code,{}).get('bond_short_name') or ''} {code}"
            remaining = target
            for qty, price in fills[a,code]:
                bought.append(f"{label}  {qty:g}手 × {price:.6f}元")
                remaining -= qty
            if remaining < 0:
                raise ValueError("Filled amount exceeds order")
            if remaining:
                why = unfilled_reason(code, a, events, bars, basic, limit)
                missed.append(f"{label}  {remaining:g}手（{why}）")
        cash = Decimal(ledger[a]["cash"])
        section = [f"\n{a}　收盘剩余现金 {cash:,.2f} 元"]
        section.extend(["已买入", *bought] if bought else ["已买入：无"])
        section.extend(["未成交", *missed] if missed else ["未成交：无"])
        lines.append("\n".join(section))
    return lines
