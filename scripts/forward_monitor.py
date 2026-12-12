"""Read-only market monitoring after the research window. Run from repository root."""

import argparse
import calendar
import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

import pandas as pd
import requests
import yaml
import numpy as np
from public_notices import collect

from quant_cb.config import load
from quant_cb.provider import BOND_FIELDS, Client
from quant_cb.strategy import instrument_mask

TZ = ZoneInfo("Asia/Shanghai")
DAY = timedelta(days=1)
STATE = Path(os.environ.get("QUANT_CB_STATE", "/var/lib/quant-cb"))
PHASE = "签字前行情监测。账户、持仓、订单、净值及成交偏差尚未启用。"


def save(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        mode="w", dir=path.parent, encoding="utf8", delete=False
    ) as out:
        out.write(content)
    os.replace(out.name, path)


def session_calendar(client, start, end):
    stamp = lambda d: d.strftime("%Y%m%d")
    frame = client.frame(
        "trade_cal",
        {"exchange": "SSE", "start_date": stamp(start), "end_date": stamp(end)},
    )
    expected = pd.date_range(start, end).strftime("%Y%m%d")
    if (
        sorted(frame.cal_date) != sorted(expected)
        or not frame.is_open.isin([0, 1]).all()
    ):
        raise ValueError("上交所日历不完整")
    return sorted(
        date.fromisoformat(v) for v in frame.loc[frame.is_open.eq(1), "cal_date"]
    )


def check_quote(code, day, row):
    number, exchange = code.split(".")
    symbol = exchange.lower() + number
    rsp = requests.get(
        "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
        params={"param": f"{symbol},day,{day},{day},10,"},
        timeout=15,
    )
    rsp.raise_for_status()
    records = rsp.json()["data"][symbol]["day"]
    [bar] = [bar for bar in records if bar[0] == str(day)]
    return {
        "code": code,
        "primary_open": float(row.open),
        "primary_close": float(row.close),
        "second_open": float(bar[1]),
        "second_close": float(bar[2]),
        "url": rsp.url,
        "second_bar": bar,
        "matches": bool(
            max(abs(float(bar[1]) - row.open), abs(float(bar[2]) - row.close)) < 0.00051
        ),
    }


def prepare_market(day):
    """Only unsealed, failed observations may be superseded. Retain the entire attempt."""
    raw = STATE / "market" / str(day)
    if not raw.exists():
        if (STATE / "forward-inputs" / str(day) / "manifest.json").is_file():
            raise ValueError(f"{day} 已封存输入缺少原始行情")
        return True
    summary = raw / "summary.json"
    if summary.exists():
        info = json.loads(summary.read_text(encoding="utf8"))
        checks = json.loads((raw / "crosscheck.json").read_text(encoding="utf8"))
        if (
            checks
            and all(x["matches"] for x in checks)
            and not any(info.get(k) for k in ("mismatches", "vwap", "invalid"))
            and not (raw / "review-required.json").exists()
        ):
            return False
    if (STATE / "forward-inputs" / str(day) / "manifest.json").is_file():
        raise ValueError(f"{day} 已封存行情须登记更正")
    archive = (
        STATE / "market-attempts" / str(day) / datetime.now(TZ).strftime("%H%M%S-%f")
    )
    archive.parent.mkdir(parents=True, exist_ok=True)
    raw.rename(archive)
    return True


def invalid_bars(bars):
    fields = ["open", "high", "low", "close", "pre_close", "amount"]
    live = bars.vol.gt(0)
    bad = ~np.isfinite(bars.vol) | bars.vol.lt(0) | (bars.vol.eq(0) & bars.amount.gt(0))
    prices = bars[fields]
    bad |= live & (
        ~np.isfinite(prices).all(axis=1)
        | prices.le(0).any(axis=1)
        | bars.high.lt(bars[["open", "close", "low"]].max(axis=1))
        | bars.low.gt(bars[["open", "close", "high"]].min(axis=1))
    )
    return sorted(bars.loc[bad, "ts_code"])


def check_sample(active, day, previous, unusual):
    books = STATE / "forward-v1/days" / str(previous)
    priority = set()
    for name in ("holdings", "orders"):
        path = books / (name + ".csv")
        if path.is_file():
            frame = pd.read_csv(path)
            priority.update(frame.loc[frame.account.str.startswith("C"), "code"])
    chosen = set(unusual)
    for exchange in ("SH", "SZ"):
        codes = sorted(c for c in active.index if c.endswith("." + exchange))
        for pool in ([c for c in codes if c in priority], codes):
            if pool:
                chosen.add(pool[day.toordinal() % len(pool)])
    return sorted(chosen)


def day_report(client, cfg, day, previous_calendar_day):
    compact = day.strftime("%Y%m%d")
    bars = client.frame("cb_daily", {"trade_date": compact}, BOND_FIELDS)
    if (
        bars.empty
        or bars.trade_date.ne(compact).any()
        or bars.ts_code.duplicated().any()
    ):
        raise ValueError(f"{day} 行情缺失、日期错误或记录重复")
    basic = client.frame(
        "cb_basic",
        {},
        "ts_code,exchange,cb_type,bond_full_name,bond_short_name,list_date,delist_date",
    )
    scope = basic[instrument_mask(basic, cfg.universe)].set_index("ts_code")
    active = (
        bars[bars.ts_code.isin(scope.index) & bars.vol.gt(0)]
        .set_index("ts_code")
        .sort_index()
    )
    if active.empty:
        raise ValueError(f"{day} 范围内无成交")
    index_frames = []
    rules = yaml.safe_load(Path("config/data.yaml").read_text(encoding="utf8"))
    for code in (cfg.backtest.benchmark_index, rules["equity_index"]):
        quote = client.frame("index_daily", {"ts_code": code, "trade_date": compact})
        if len(quote) != 1 or (quote.ts_code.iloc[0], quote.trade_date.iloc[0]) != (
            code,
            compact,
        ):
            raise ValueError(f"{day} 基准指数 {code} 行情未就绪")
        index_frames.append(quote)
    index = pd.concat(index_frames)
    vwap = active.amount * 10000 / (active.vol * cfg.execution.lot_bonds)
    tol = rules["vwap_tolerance"]
    unit_bad = active.index[
        ~vwap.between(active.low * (1 - tol), active.high * (1 + tol))
    ]
    invalid = invalid_bars(bars[bars.ts_code.isin(scope.index)])
    bad_prices = active.index.isin(invalid)
    move = (active.close / active.pre_close - 1).abs()
    unusual = active.index[
        bad_prices
        | ((move > 0.20001) & scope.list_date.reindex(active.index).ne(compact))
    ]
    listed = scope.index[
        scope.list_date.fillna("99999999").le(compact)
        & scope.delist_date.fillna("99999999").gt(compact)
    ]
    missing = sorted(set(listed) - set(active.index))
    checks = []
    raw = STATE / "market" / str(day)
    for name, frame in (
        ("cb_daily", bars),
        ("cb_basic", basic),
        ("index_daily", index),
    ):
        save(raw / f"{name}.csv", frame.to_csv(index=False))
    if not invalid:
        for code in check_sample(active, day, previous_calendar_day, unusual):
            checks.append(check_quote(code, day, active.loc[code]))
            save(
                raw / "crosscheck.json",
                json.dumps(checks, ensure_ascii=False, indent=2),
            )
    # Collect non-trading-day disclosures as well. These are indexed titles as observed.
    notices = collect("bond_category", previous_calendar_day + DAY, day)
    for name, obj in (("notices", notices), ("crosscheck", checks)):
        save(raw / f"{name}.json", json.dumps(obj, ensure_ascii=False, indent=2))
    a7 = {
        "price_or_daily_move": list(unusual),
        "listed_without_trades": missing,
        "vwap_outside_range": list(unit_bad),
        "missing_fields": bars.isna().sum().to_dict(),
        "invalid_bars": invalid,
    }
    save(raw / "exceptions.json", json.dumps(a7, ensure_ascii=False, indent=2))
    mismatches = sum(not r["matches"] for r in checks)
    previous = STATE / "market" / str(previous_calendar_day) / "summary.json"
    prior_count = (
        json.loads(previous.read_text(encoding="utf8"))["traded"]
        if previous.exists()
        else None
    )
    change = (
        f"，较上一交易日 {len(active) - prior_count:+d} 只"
        if prior_count is not None
        else "（监测首日）"
    )
    lines = [
        f"# 转债行情监测日报 {day}",
        "",
        PHASE,
        "",
        f"- A1 隐含成交均价超出容差 {len(unit_bad)} 只。",
        f"- A2 策略券种有成交 {len(active)} 只{change}，两个基准指数均已更新。",
        f"- A7 成交价格或涨跌异常 {len(unusual)} 只，已上市但无成交 {len(missing)} 只（待核对）。",
        f"- Tushare 与腾讯未复权日线抽查 {len(checks)} 只，开盘或收盘差异 {mismatches} 只。",
        "",
        "## 巨潮可转债分类公告",
        "",
        f"覆盖 {previous_calendar_day + DAY} 至 {day}，本次采集时共 {len(notices)} 条。",
    ]
    for item in notices:
        lines.append(
            f"- {item['name']} · [{item['title']}](https://static.cninfo.com.cn/{item['path']})"
        )
    lines.extend(["", f"行情、核对价格及异常明细见 `market/{day}/`。"])
    save(STATE / "reports/daily" / f"{day}.md", "\n".join(lines) + "\n")
    # Commit marker is published only after all evidence and the report are durable on disk.
    summary = {
        "day": str(day),
        "traded": len(active),
        "notices": len(notices),
        "vwap": len(unit_bad),
        "prices": len(unusual),
        "missing": len(missing),
        "checked": len(checks),
        "mismatches": mismatches,
        "invalid": len(invalid),
        "provider_fallbacks": getattr(client, "log", []),
        "status": "review"
        if (invalid or mismatches or len(unit_bad) or not checks)
        else "checked",
        "collected": datetime.now(TZ).isoformat(),
        "index_close": dict(zip(index.ts_code, index.close)),
    }
    save(raw / "summary.json", json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"daily {day} {summary['status']} ({len(active)} traded)", flush=True)


def periods(kind, sessions, start, cutoff, today):
    groups = {}
    for day in sessions:
        if day < start or day > cutoff:
            continue
        monday = day - DAY * day.weekday()
        key = str(monday) if kind == "weekly" else day.strftime("%Y-%m")
        groups.setdefault(key, []).append(day)
    for key, days in groups.items():
        last = days[-1]
        if kind == "weekly":
            sunday = last + DAY * (6 - last.weekday())
            if any(last < d <= sunday for d in sessions):
                continue
        else:
            end = last.replace(day=calendar.monthrange(last.year, last.month)[1])
            first = end + DAY
            weekend = first + DAY * max(0, 5 - first.weekday())
            if today < weekend:
                continue
        yield key, days


def rollup(kind, key, days):
    out = STATE / "reports" / kind / f"{key}.md"
    if out.exists():
        return
    rows = [
        json.loads(
            (STATE / "market" / str(d) / "summary.json").read_text(encoding="utf8")
        )
        for d in days
    ]
    label = "周" if kind == "weekly" else "月"
    lines = [
        f"# 转债行情监测{label}报 {key}",
        "",
        PHASE,
        "",
        f"实际覆盖 {days[0]} 至 {days[-1]}，共 {len(days)} 个交易日。",
        "",
        "| 日期 | 成交券 | 公告 | 均价超限 | 价格异常 | 无成交待核 | 跨源差异 / 抽查 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for r in rows:
        lines.append(
            f"| [{r['day']}](../daily/{r['day']}.md) | {r['traded']} | {r['notices']} | {r['vwap']} | {r['prices']} | {r['missing']} | {r['mismatches']} / {r['checked']} |"
        )
    save(out, "\n".join(lines) + "\n")
    print(f"{kind} {key} OK", flush=True)


def main():
    import fcntl

    parser = argparse.ArgumentParser()
    parser.add_argument("kind", choices=["daily", "weekly", "monthly"])
    kind = parser.parse_args().kind
    client, cfg = Client(), load()
    now = datetime.now(TZ)
    today = now.date()
    cutoff = today if now.hour >= 18 else today - DAY
    start = cfg.backtest.holdout_end + DAY
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / ".monitor.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        sunday = today + DAY * (6 - today.weekday())
        sessions = session_calendar(client, cfg.backtest.holdout_end, sunday)
        days = [d for d in sessions if start <= d <= cutoff]
        if kind == "daily":
            for d in days:
                if not (STATE / "market" / str(d) / "summary.json").exists():
                    day_report(client, cfg, d, sessions[sessions.index(d) - 1])
        else:
            for key, dates in periods(kind, sessions, start, cutoff, today):
                rollup(kind, key, dates)
        print(f"{kind}: checked through {cutoff}, Shanghai time", flush=True)


if __name__ == "__main__":
    main()
