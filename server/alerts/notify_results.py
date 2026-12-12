"""Notify Feishu when quant-cb seals new reports or paper-account results."""
import argparse
import csv
import hashlib
import http.client
import json
import math
import os
import re
import sqlite3
import sys
import time
from collections import Counter
from contextlib import closing
from datetime import date, datetime, time as clock_time
from pathlib import Path
from zoneinfo import ZoneInfo


sys.path.insert(0, str(Path(__file__).resolve().parent))
import monday_fills

CANON = Path("/var/lib/quant-cb")
VALUATION_WAIT = Path("/var/lib/quant-cb-valuation-wait")
ATTRIBUTION = Path("/var/lib/quant-cb-observations/attribution")
OUTBOX = Path("/var/lib/quant-cb-result-notifications")
REPO = "https://github.com/attention-ai-yee/quant-cb"
TZ = ZoneInfo("Asia/Shanghai")


def load(path):
    return json.loads(path.read_text(encoding="utf8"))


def records(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def daily(folder):
    raw = load(folder)
    return [
        f"【可转债行情日报】{raw['day']}",
        "当日行情及前向输入已封存。",
        f"有成交 {raw['traded']} 只，已上市无成交待核 {raw['missing']} 只。",
        f"成交均价超限 {raw['vwap']} 只，价格异常 {raw['prices']} 只。",
        f"双源抽查 {raw['checked']} 只，开盘或收盘差异 {raw['mismatches']} 只。巨潮公告 {raw['notices']} 条。",
        f"中证转债指数收盘 {float(raw['index_close']['000832.CSI']):,.3f}。",
    ]


def rollup(report, kind):
    rows = []
    for line in report.read_text(encoding="utf8").splitlines():
        if not line.startswith("| ["):
            continue
        match = re.fullmatch(r"\| \[(\d{4}-\d\d-\d\d)\]\([^)]*\) \| (\d+) \| (\d+) \| (\d+) \| (\d+) \| (\d+) \| (\d+) / (\d+) \|", line)
        if not match:
            raise ValueError("Unrecognized archived rollup row")
        rows.append((match[1], *map(int,match.groups()[1:])))
    if not rows:
        raise ValueError("No completed sessions in rollup")
    return [
        f"【可转债行情{'周' if kind=='weekly' else '月'}报】{rows[0][0]} 至 {rows[-1][0]}",
        f"共 {len(rows)} 个交易日。最后一天成交 {rows[-1][1]} 只，全期公告 {sum(r[2] for r in rows)} 条。",
        f"双源抽查 {sum(r[7] for r in rows)} 券次，差异 {sum(r[6] for r in rows)} 券次。",
        f"全期成交均价超限 {sum(r[3] for r in rows)} 券次，价格异常 {sum(r[4] for r in rows)} 券次。",
    ]


def calendar_dates(path):
    import pyarrow.parquet as parquet

    rows = parquet.read_table(path, columns=["cal_date", "is_open"]).to_pylist()
    flags = {datetime.strptime(r["cal_date"], "%Y%m%d").date(): int(r["is_open"]) for r in rows}
    return flags, sorted(day for day, is_open in flags.items() if is_open == 1)


def waiting_for_first(calendar, day, effective):
    flags, sessions = calendar
    if day not in sessions or effective.date() not in flags or len(sessions) < 2:
        return None
    # Use the signed runner's exchange-week boundary, including holiday-shortened weeks.
    if "/opt/quant-cb/project" not in sys.path:
        sys.path.insert(0, "/opt/quant-cb/project")
    from forward_cb.runner import first_signal
    through = sessions[-2]  # The last session has no known successor in this snapshot.
    expected_days = range(effective.date().toordinal(), through.toordinal() + 1)
    if any(date.fromordinal(n) not in flags for n in expected_days):
        return None
    first = first_signal(sessions, through, effective)
    return first if first and day < first else None


def waiting_message(day, first):
    return [
        f"【可转债模拟收盘信号】{day}",
        "今日无操作，各模拟账户空仓。",
        f"按已签署计划，首次建仓评估在 {first} 收盘。",
    ]


def scheduled_status(root, effective, now, first_book):
    day = now.date()
    due = datetime.combine(day, clock_time(18), TZ)
    if effective is None or not effective <= due <= now:
        return
    if (root/"forward-v1/days"/str(day)/"meta.json").is_file():
        return
    # The previous close's published calendar can confirm today's session before the new feed arrives.
    for path in sorted((root/"forward-inputs").glob("*/manifest.json"), reverse=True):
        archived = path.parent.name
        if archived > day.isoformat():
            continue
        cal = path.with_name("announced_calendar.parquet")
        if not cal.is_file():
            continue
        calendar = calendar_dates(cal)
        if day not in calendar[0]:
            continue
        if day not in calendar[1]:
            return
        first = first_book if first_book and day < first_book else None
        if first_book is None:
            first = waiting_for_first(calendar, day, effective)
        if first:
            yield "prestart-signal/"+str(day), lambda:waiting_message(day, first)
        else:
            yield "awaiting-signal/"+str(day), lambda:[
                f"【可转债模拟收盘进度】{day}",
                "正在核对收盘行情和估值。估值尚未发布时每 15 分钟重试，日账封存后另发正式信号。"
            ]
        return


def account_summary(folder, calendar_path):
    meta = load(folder/"meta.json")
    day = meta["day"]
    header = [f"【可转债模拟收盘信号】{day}"]
    quality = folder / "feature-quality.json"
    if quality.is_file():
        missing = [row["feature"] for row in load(quality) if row["over_threshold"]]
        if missing:
            header.append("C3 原始特征缺失率超过 5% " + "、".join(missing))
    next_day = None
    if calendar_path.is_file():
        _, sessions = calendar_dates(calendar_path)
        next_day = next((d for d in sessions if d.isoformat() > day), None)
    if next_day:
        header.append(f"下一模拟执行窗口为 {next_day} 开盘。")
        if datetime.now(TZ) >= datetime.combine(next_day, clock_time(9, 30), TZ):
            header.append("历史信号补发，该次开盘执行窗口已过。")
    if day == meta["first"]:
        header.append("首次建仓信号，待下一交易日开盘模拟执行。")
    elif meta["month_end"] or meta["week_end"]:
        header.append("本次收盘检查" + ("月度和周度" if meta["month_end"] and meta["week_end"] else "月度" if meta["month_end"] else "周度") + "调仓。")
    if meta["recovered"]:
        header.append("本日账本由补跑生成。")
    if meta.get("missed_open"):
        header.append("前一交易日的挂单在本日开盘时尚未封存，本次开盘未撮合。")
    quantities = {(h["account"],h["code"]):float(h["lots"]) for h in records(folder/"holdings.csv")}
    traded = Counter((t["account"],t["side"]) for t in records(folder/"trades.csv"))
    pending = {}
    for o in records(folder/"orders.csv"):
        if not o["account"].startswith("C"):
            continue
        if o["unit"] != "lots":
            raise ValueError("Unexpected candidate order unit")
        delta = float(o["target"]) - quantities.get((o["account"],o["code"]),0)
        if delta:
            tag = ("待买" if delta>0 else "待卖") if o["signal"]==day else ("续挂买" if delta>0 else "续挂卖")
            pending.setdefault((o["account"],tag),[]).append(f"{o['code']}×{abs(delta):g}手")
    if pending:
        header.append("模拟买卖按账户列示，续挂表示此前收盘的订单仍待成交。")
    else:
        header.append("各候选账户均无待执行买卖。")
    benchmarks = []
    for r in sorted(records(folder/"accounts.csv"),key=lambda r:r["account"]):
        a = r["account"]
        nav = float(r["nav"])
        if not a.startswith("C"):
            benchmarks.append(f"{a} {nav:,.2f}")
            continue
        header.append(f"{a}　资产 {nav:,.2f} 元，现金 {float(r['cash']):,.2f} 元，持仓 {int(float(r['count']))} 只，今日买/卖成交 {traded[a,'buy']}/{traded[a,'sell']} 笔。" + (" 已触发安全停止。" if r.get("stopped","").lower()=="true" else ""))
        account_orders = [tag+" "+"、".join(sorted(pending[a,tag])) for tag in ("待买","待卖","续挂买","续挂卖") if (a,tag) in pending]
        header.extend(account_orders or ["继续持有，无待执行订单。" if int(float(r["count"])) else "保持空仓，无待执行订单。"])
    if benchmarks:
        header.append("基准资产（元）："+"；".join(benchmarks))
    return header


def observation_lines(folder, revision):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", revision):
        raise ValueError("Invalid active revision")
    through = load(folder/"meta.json")["through"]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", through) or through[:7]!=folder.name:
        raise ValueError("Month and observation dates differ")
    report = ATTRIBUTION/revision/folder.name/through
    if not (report/"manifest.json").is_file():
        return ["当月的独立归因尚无封存凭证。"]
    manifest = load(report/"manifest.json")
    comparisons = report/"comparisons.csv"
    if (manifest["revision"]!=revision or not manifest["month_end"] or manifest["through"]!=through
            or hashlib.sha256(comparisons.read_bytes()).hexdigest()!=manifest["files"][comparisons.name]):
        raise ValueError("Attribution receipt mismatch")
    official = {r["account"]: float(r["month_return"]) for r in records(folder/"metrics.csv")}
    rows = records(comparisons)
    expected = {(f"{kind}-{cap}k",f"C1-{cap}k") for cap in (20,40) for kind in ("C3","C1-W")}
    if len(rows)!=len(expected) or {(r["candidate"],r["baseline"]) for r in rows}!=expected:
        raise ValueError("Incomplete monthly comparisons")
    lines=["当月归因观察，不参与判据"]
    for r in rows:
        delta = float(r["difference"])
        cost = float(r["commission_difference"])+float(r["slip_difference"])
        observed = official[r["candidate"]]-official[r["baseline"]]
        if not math.isfinite(cost) or not math.isfinite(delta) or not math.isclose(delta,observed,abs_tol=1e-9):
            raise ValueError("Attribution differs from official monthly returns")
        lines.append(f"{r['candidate']} 比 {r['baseline']} 收益相差 {100*delta:+.3f} 点，"
                     f"佣金和滑点合计相差 {cost:+.2f} 元。")
    return lines


def monthly(folder, receipt, revision=None):
    mark = load(receipt)
    month = folder.name
    suffix = "/corrections/"+mark["correction"] if mark.get("correction") else ""
    if not re.fullmatch(r"[0-9a-f]{40}",mark["commit"]):
        raise ValueError("Invalid publication receipt")
    header = [f"【可转债前向模拟月报{' · 更正' if suffix else ''}】{month}"]
    for row in sorted(records(folder/"metrics.csv"),key=lambda r:r["account"]):
        header.append(f"{row['account']}　本月 {float(row['month_return']):+.2%}，累计 {float(row['total_return']):+.2%}，最大回撤 {float(row['max_drawdown']):.2%}。")
    for d in load(folder/"decisions.json"):
        header.append(f"{d['months']} 个月评估结果：" + ("、".join(d["selected"]) or "无候选通过"))
    header.append(f"{REPO}/blob/{mark['commit']}/runs/forward-v1/{month}{suffix}/report.md")
    if revision:
        try:
            header.extend(observation_lines(folder,revision))
        except (ValueError,KeyError,TypeError,OSError):
            header.append("独立归因凭证需核实，正式月报与判据照常发送。")
    return header


def events(canonical, now=None):
    sys.path.insert(0, "/opt/quant-cb/project")
    from forward_cb.state import active_state
    root = active_state(canonical)
    books = root/"forward-v1"
    receipt = canonical/"forward-v1/registration.json"
    book_dates = sorted((books/"days").glob("*/meta.json"))
    first_book = date.fromisoformat(book_dates[0].parent.name) if book_dates else None
    now = now or datetime.now(TZ)
    effective = None
    try:
        effective = datetime.fromisoformat(load(receipt)["effective"]).astimezone(TZ) if receipt.is_file() else None
        yield from scheduled_status(root, effective, now, first_book)
    except Exception as exc:
        yield "scheduled-status/"+str(now.date()), failed_render(exc)
    for summary in sorted((root/"market").glob("*/summary.json")):
        day = summary.parent.name
        if not (root/"reports/daily"/(day+".md")).is_file():
            continue
        if (root/"forward-inputs"/day/"manifest.json").is_file():
            yield "daily/"+day, lambda s=summary:daily(s)
            session = date.fromisoformat(day)
            due = datetime.combine(session, clock_time(18), TZ)
            if effective is None or not effective <= due <= now:
                continue
            if first_book is not None and session >= first_book:
                continue
            calendar_path = root/"forward-inputs"/day/"announced_calendar.parquet"
            if first_book is not None:
                first = first_book  # A sealed market report is emitted only for a trading session.
            elif calendar_path.is_file():
                try:
                    first = waiting_for_first(calendar_dates(calendar_path), session, effective)
                except Exception as exc:
                    yield "prestart-signal/"+day, failed_render(exc)
                    continue
            else:
                first = None
            if first:
                yield "prestart-signal/"+day, lambda d=day,f=first:waiting_message(d,f)
        elif (VALUATION_WAIT/(day+".pending")).is_file():
            yield "awaiting-signal/"+day, lambda d=day:[
                f"【可转债估值待发布】{d}",
                "成交行情已保存，Tushare 日终估值待发布。服务器每 15 分钟检查，补齐并封存后推送日报。",
            ]
    for notice in sorted((books/"correction-notes").glob("*.json")):
        def correction(path=notice):
            r = load(path)
            return [f"【前向模拟账本更正】{r['id']}",f"影响区间 {r['start']} 至 {r['through']}。",str(r["reason"])[:500]]
        yield "correction/"+notice.stem, correction
    for path in book_dates:
        # Corrected historical orders are reported separately to avoid stale trading signals.
        def accounts(p=path):
            if load(p).get("correction"):
                return []
            return account_summary(p.parent, root/"forward-inputs"/p.parent.name/"announced_calendar.parquet")
        yield "accounts/"+path.parent.name, accounts
    if (books/"days/2026-12-07/meta.json").is_file():
        yield "execution-detail/2026-12-07", lambda: monday_fills.render(root)
    for kind in ("weekly","monthly"):
        for report in sorted((root/"reports"/kind).glob("*.md")):
            yield f"market-{kind}/{report.stem}", lambda p=report,k=kind:rollup(p,k)
    for receipt in sorted((books/"published").glob("*.json")):
        folder = books/"months"/receipt.stem
        try:
            mark = load(receipt)
        except Exception as exc:
            yield "publication-receipt/"+receipt.stem, failed_render(exc)
            continue
        key = f"forward-month/{receipt.stem}/{mark.get('correction','original')}"
        def published(p=folder,r=receipt):
            if not (p/"report.md").is_file() or not (p/"meta.json").is_file():
                raise ValueError("Publication is missing a sealed report")
            return monthly(p,r,root.parent.name if root!=canonical else "original")
        yield key, published


def failed_render(exc):
    def render():
        raise exc
    return render


def parts(lines):
    if not lines:
        return []
    chunks = [""]
    for line in lines:
        if len(line.encode())>12800:
            raise ValueError("Abnormally large report line")
        if len((chunks[-1]+line).encode())>14500:
            chunks.append("")
        chunks[-1] += line+"\n"
    return [p.rstrip() if len(chunks)==1 else f"{lines[0]}（{i+1}/{len(chunks)}）\n"+p.rstrip() for i,p in enumerate(chunks)]


def send(message):
    webhook = (Path(os.environ["CREDENTIALS_DIRECTORY"])/"webhook").read_text().strip()
    endpoint = re.fullmatch(r"https://open[.]feishu[.]cn(/open-apis/bot/v2/hook/[a-fA-F0-9-]{36})",webhook)
    if not endpoint:
        raise ValueError("Invalid webhook configuration")
    payload = json.dumps({"msg_type":"text","content":{"text":message}},ensure_ascii=False).encode()
    conn = http.client.HTTPSConnection("open.feishu.cn",timeout=10)
    try:
        conn.request("POST",endpoint[1],payload,{"Content-Type":"application/json; charset=utf-8"})
        response = conn.getresponse()
        if response.status!=200:
            raise RuntimeError(f"HTTP {response.status}")
        result = json.loads(response.read(8192))
        code = result.get("code",result.get("StatusCode"))
        if type(code) is not int or code!=0:
            raise RuntimeError(f"Feishu code {code if type(code) is int else 'unavailable'}")
    finally:
        conn.close()


def process(root, db, push, *, bootstrap=None, pause=0.8, now=None):
    db.execute("CREATE TABLE IF NOT EXISTS sent (key TEXT PRIMARY KEY, at TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS failures (key TEXT PRIMARY KEY, category TEXT, at TEXT)")
    def mark(key):
        with db:
            db.execute("INSERT OR IGNORE INTO sent VALUES (?,?)",(key,datetime.now(TZ).isoformat()))
        seen.add(key)
    if bootstrap and db.execute("SELECT 1 FROM sent LIMIT 1").fetchone():
        raise ValueError("Already bootstrapped")
    seen = {r[0] for r in db.execute("SELECT key FROM sent")}
    seen.update(k.replace("valuation-wait/", "awaiting-signal/") for k in tuple(seen) if k.startswith("valuation-wait/"))
    successes = 0
    failed = set()
    for key,make in events(root, now):
        if key in seen:
            continue
        if bootstrap:
            if key != "daily/"+bootstrap:
                mark(key)
            continue
        try:
            for i,msg in enumerate(parts(make())):
                delivery = f"{key}#{i+1}"
                if delivery not in seen:
                    if successes:
                        time.sleep(pause)
                    push(msg)
                    mark(delivery)
                    print(f"Feishu accepted {delivery}",flush=True)
                    successes+=1
            mark(key)
        except Exception as exc:
            failed.add(key)
            category = type(exc).__name__
            print(f"Feishu event failed {key} {category}", file=sys.stderr, flush=True)
            with db:
                db.execute("INSERT OR REPLACE INTO failures VALUES (?,?,?)",
                           (key, category, datetime.now(TZ).isoformat()))
    with db:
        for (key,) in db.execute("SELECT key FROM failures").fetchall():
            if key not in failed:
                db.execute("DELETE FROM failures WHERE key=?", (key,))
    if failed:
        raise RuntimeError(f"{len(failed)} notification events require retry")
    return successes


if __name__=="__main__":
    import fcntl
    ap=argparse.ArgumentParser()
    ap.add_argument("--bootstrap-except-daily")
    args=ap.parse_args()
    try:
        with (OUTBOX/"dispatch.lock").open("a") as lock, closing(sqlite3.connect(OUTBOX/"receipts.sqlite")) as db:
            fcntl.flock(lock,fcntl.LOCK_EX)
            count=process(CANON,db,send,bootstrap=args.bootstrap_except_daily)
            print(f"New Feishu deliveries: {count}",flush=True)
    except Exception as exc:
        # An HTTP error must not leak the credential or raw response.
        print(f"Notification failed: {exc if type(exc) is RuntimeError else type(exc).__name__}",file=sys.stderr)
        raise SystemExit(1) from None

