"""Closing jobs for the signed, simulation-only forward experiment."""

import argparse
import calendar
import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

import pandas as pd

from forward_cb.publication import ROOT, publish, registration
from forward_cb.continuity import Provider
from forward_cb.terminal import check_label_evidence

sys.path.insert(0, str(ROOT / "scripts"))
TZ = ZoneInfo("Asia/Shanghai")
DAY = timedelta(days=1)


def close_flags(sessions, day):
    i = sessions.index(day)
    if i + 1 >= len(sessions):
        raise ValueError("需要下一个官方交易日确定周期边界")
    following = sessions[i + 1]
    return day.isocalendar()[:2] != following.isocalendar()[:2], (
        day.year,
        day.month,
    ) != (following.year, following.month)


def first_signal(sessions, cutoff, activated):
    return next(
        (
            day
            for day in sessions
            if day <= cutoff
            and datetime.combine(day, time(15), TZ) > activated
            and close_flags(sessions, day)[0]
        ),
        None,
    )


def atomic_dir(dest, write):
    """The directory rename commits all accounts and benchmarks together."""
    if dest.exists():
        if not dest.is_dir() or not (dest / "meta.json").is_file():
            raise ValueError(f"持久化目录不完整 {dest}")
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dest.parent) as tmp:
        staged = Path(tmp) / "new"
        staged.mkdir()
        write(staged)
        if not (staged / "meta.json").is_file():
            raise ValueError("缺少提交标记")
        staged.rename(dest)
    return True


def snapshots(state, day):
    files = [
        f
        for f in sorted((state / "forward-v1/days").glob("*/weekly_snapshot.csv"))
        if f.parent.name < str(day)
    ]
    if not files:
        return pd.DataFrame()
    return pd.concat(
        pd.read_csv(f, parse_dates=["day"], index_col=["day", "code"]) for f in files
    )


def safety_today(accounts, previous):
    """Accumulate each account's peak and worst drawdown from its opening capital."""
    rows = accounts.set_index("account")
    capital = pd.Series(
        {name: int(name.rsplit("-", 1)[1][:-1]) * 1000 for name in rows.index}
    )
    last_peak = previous.peak_nav if previous is not None else capital
    last_drawdown = (
        previous.max_drawdown
        if previous is not None
        else pd.Series(0.0, index=rows.index)
    )
    if set(last_peak.index) != set(rows.index):
        raise ValueError("当日账户与上次登记的账户不一致")
    rows["peak_nav"] = pd.concat([last_peak, rows.nav], axis=1).max(axis=1)
    rows["max_drawdown"] = pd.concat(
        [last_drawdown, 1 - rows.nav / rows.peak_nav], axis=1
    ).max(axis=1)
    rows["stopped"] = rows.max_drawdown.gt(0.25)
    return rows.reset_index()


def missed_openings(days_dir, sessions):
    """The previous sealed close includes all outstanding orders, including carryovers."""
    missed = set()
    for previous, day in zip(sessions, sessions[1:]):
        meta = json.loads(
            (days_dir / str(previous) / "meta.json").read_text(encoding="utf8")
        )
        published = datetime.fromisoformat(meta["recorded_at"])
        if published.tzinfo is None:
            raise ValueError(f"{previous} 信号时间缺少时区")
        if published >= datetime.combine(day, time(9, 30), TZ):
            missed.add(pd.Timestamp(day))
    return missed


def exit_layout(frame, path):
    """Use the archived display order of simultaneous risk exits, never archived values.

    Only run after every calculation. No buy, cash amount, quantity or instruction
    is taken from an older book. The byte guard still compares every output field.
    """
    original = pd.read_csv(path, dtype=str)
    if not len(frame) or len(original) != len(frame):
        return frame, []
    changes = []
    order = list(range(len(frame)))
    for account, rows in frame.groupby("account", sort=False):
        slots = rows.index[rows.reason.astype(str).str.startswith("E")]
        if len(slots) < 2:
            continue
        before, after = original.loc[slots], frame.loc[slots]
        if "side" in rows and not (
            after.side.eq("sell").all() and before.side.eq("sell").all()
        ):
            continue
        if "target" in rows and not after.target.eq(0).all():
            continue
        if (
            not before.account.eq(account).all()
            or before.code.duplicated().any()
            or after.code.duplicated().any()
            or set(before.code) != set(after.code)
        ):
            continue
        if before.code.tolist() != after.code.tolist():
            lookup = dict(zip(after.code, slots))
            for slot, code in zip(slots, before.code):
                order[slot] = lookup[code]
            changes.append(
                {
                    "file": path.name,
                    "account": account,
                    "computed": after.code.tolist(),
                    "display": before.code.tolist(),
                }
            )
    return frame.iloc[order], changes


def process_day(
    state,
    first,
    day,
    sessions,
    record,
    today,
    *,
    clock=lambda: datetime.now(TZ),
    layout=None,
):
    from forward_engine import run_all

    from forward_cb import feed, models
    from quant_cb.config import load

    output = state / "forward-v1/days" / str(day)
    week, month = close_flags(sessions, day)

    def write(staged):
        cfg = load()
        market = feed.load_market(state, first, day)
        if (
            pd.Timestamp(market.sessions[-1]).date() != day
            or market.panel.index.get_level_values("day").max().date() > day
        ):
            raise ValueError("前向行情必须准确截止当前收盘")
        past = [d for d in sessions if first <= d <= day]
        missed = missed_openings(output.parent, past)
        saved = (
            None
            if day == first
            else pd.read_csv(
                output.parent / str(past[-2]) / "accounts.csv",
                float_precision="round_trip",
            ).set_index("account")
        )
        weeks = [d for d in past if close_flags(sessions, d)[0]]
        score_dates = [d for d in past if d == first or any(close_flags(sessions, d))]
        included = models.admission()["included"]
        predictions = None
        if included:
            earlier = [
                pd.read_csv(
                    output.parent / str(d) / "model_scores.csv",
                    parse_dates=["day"],
                    index_col=["day", "code"],
                    float_precision="round_trip",
                ).prediction
                for d in score_dates
                if d < day
            ]
            if day in score_dates:
                store = feed.open_store(state, day)
                try:
                    dates = pd.DatetimeIndex([day])
                    eligible, missing, retention = models.features(
                        store, market, models.bounded_config(cfg, dates[-1]), dates
                    )
                    scores = models.predict_frame(
                        pd.concat(
                            [eligible, retention], verify_integrity=True
                        ).sort_index(),
                        cfg,
                    )
                    eligible.droplevel("day").to_json(
                        staged / "feature-ranks.json",
                        orient="index",
                        double_precision=15,
                    )
                    missing.to_json(
                        staged / "feature-quality.json",
                        orient="records",
                        date_format="iso",
                    )
                    if missing.over_threshold.any():
                        print(
                            f"{day} C3 特征缺失超过阈值 {missing.loc[missing.over_threshold, 'feature'].tolist()}"
                        )
                finally:
                    store.db.close()
                scores.to_csv(
                    staged / "model_scores.csv",
                    float_format="%.17g",
                    lineterminator="\n",
                )
                earlier.append(scores)
            predictions = pd.concat(earlier, verify_integrity=True)
        results = run_all(
            market,
            cfg,
            first,
            day,
            pd.DatetimeIndex(sessions),
            predictions,
            random_workers=int(os.environ.get("FORWARD_RANDOM_WORKERS", "2")),
            include_c3=included,
            ledger_since=past[-2] if len(past) > 1 else day,
            missed_openings=missed,
            cache_dir=state / "replay-cache",
        )
        (staged / "settlements.json").write_text(
            json.dumps(
                [row for row in results["settlements"] if row["day"] == str(day)],
                ensure_ascii=False,
                indent=2,
                allow_nan=False,
            ),
            encoding="utf8",
        )
        presentation = []
        for attr, name in (
            ("nav", "accounts"),
            ("holdings", "holdings"),
            ("trades", "trades"),
            ("orders", "orders"),
            ("events", "events"),
            ("cashflows", "cashflows"),
        ):
            rows = []
            for account, account_result in results["accounts"].items():
                frame = getattr(account_result, attr)
                rows.append(
                    frame.loc[pd.to_datetime(frame.day) == pd.Timestamp(day)].assign(
                        account=account
                    )
                )
            current = pd.concat(rows, ignore_index=True)
            if attr == "nav":
                current = safety_today(current, saved)
            if layout is not None and name in {"trades", "events", "orders"}:
                current, changes = exit_layout(current, layout / f"{name}.csv")
                presentation.extend(changes)
            current.to_csv(staged / f"{name}.csv", index=False, lineterminator="\n")
        r = results["random"]
        if len(r) != 4000 or r.duplicated(["capital", "frequency", "seed"]).any():
            raise ValueError("随机对照截面不完整")
        r.to_csv(staged / "random.csv", index=False, lineterminator="\n")
        prices = snapshots(state, day)
        if week:
            snap = models.weekly_snapshot(market, cfg, day, predictions)
            snap.to_csv(staged / "weekly_snapshot.csv", lineterminator="\n")
            prices = pd.concat([prices, snap]) if not prices.empty else snap
        check_label_evidence(market, cfg, prices, weeks)
        models.weekly_ic(market, cfg, prices, weeks).to_csv(
            staged / "weekly_ic.csv", index=False, lineterminator="\n"
        )
        # Reject revisions that would silently alter a previously booked NAV.
        if day != first:
            previous = past[-2]
            for account, result in results["accounts"].items():
                hist = result.nav.set_index("day").loc[pd.Timestamp(previous)]
                if any(
                    abs(float(saved.at[account, k]) - float(hist[k])) > 1e-6
                    for k in ("cash", "count", "nav")
                ):
                    raise ValueError(
                        f"{previous} {account} 账本出现修订，须保留原报告并另行更正"
                    )
        meta = {
            "day": str(day),
            "first": str(first),
            "registered_commit": record["revision"],
            "week_end": week,
            "month_end": month,
            "recorded_at": clock().isoformat(),
            "missed_open": pd.Timestamp(day) in missed,
            "feed_asof": str(day),
            "recovered": day < today,
            "historical_exit_display_order": presentation,
            "hashes": {f.name: feed.file_hash(f) for f in sorted(staged.iterdir())},
        }
        (staged / "meta.json").write_text(
            json.dumps(meta, indent=2) + "\n", encoding="utf8"
        )

    return atomic_dir(output, write)


def monthly_ready(days, first, today, calendar_days):
    keys = sorted({d.strftime("%Y-%m") for d in days if d >= first})
    for key in keys:
        month_days = [
            d for d in calendar_days if d.strftime("%Y-%m") == key and d >= first
        ]
        through = month_days[-1]
        following = (
            through.replace(day=calendar.monthrange(through.year, through.month)[1])
            + DAY
        )
        weekend = following + DAY * max(0, 5 - following.weekday())
        if today >= weekend:
            yield key, through


def report_corrections(state, month, output):
    lines = []
    for path in sorted((state / "forward-v1/correction-notes").glob("*.json")):
        item = json.loads(path.read_text(encoding="utf8"))
        if item["start"][:7] <= month <= item["through"][:7]:
            lines.extend(
                [
                    f"## {item['id']}",
                    "",
                    item["reason"],
                    "",
                    f"影响区间 {item['start']} 至 {item['through']}，修复代码 `{item['code']}`，更正于 {item['corrected_at']}。",
                    "",
                ]
            )
    if lines:
        (output / "correction.md").write_text(
            "\n".join(["# 账本更正", "", *lines]), encoding="utf8"
        )


def execute(kind, state, now, *, registration_fn=registration, client=None):
    import forward_monitor as old

    from forward_cb import feed
    from quant_cb.config import load

    canonical = state
    from forward_cb.state import active_state

    state = active_state(canonical)
    cfg = load()
    today = now.date()
    cutoff = today if now.hour >= 18 else today - DAY
    anchor = cfg.backtest.holdout_end
    if kind == "registration":
        record = registration_fn(canonical, now)
        return "signed" if record else "unsigned"
    client = client or Provider(state)
    # Calendar only. No prices are requested after the close under processing.
    sunday = today + DAY * (6 - today.weekday())
    calendar_days = old.session_calendar(client, anchor, sunday)
    days = [d for d in calendar_days if anchor < d <= cutoff]
    old.STATE = state
    old.PHASE = "交易所收盘行情监测。账户记录见已签署前向计划的独立账本。"
    registration_error = None
    try:
        record = registration_fn(canonical, now)
    except Exception as exc:
        if kind != "daily":
            raise
        # A Git outage must not also lose a complete day's data collection.
        record, registration_error = None, exc
    first = None
    if record:
        if not calendar_days or calendar_days[-1] <= cutoff:
            calendar_days = old.session_calendar(client, anchor, sunday + DAY * 14)
        first = first_signal(
            calendar_days, cutoff, datetime.fromisoformat(record["effective"])
        )
    if kind == "daily":
        for day in days:
            if isinstance(client, Provider):
                client.begin(day)
            if old.prepare_market(day):
                old.day_report(
                    client, cfg, day, calendar_days[calendar_days.index(day) - 1]
                )
            if isinstance(client, Provider):
                feed.sync_day(state, day, client=client)
            else:
                feed.sync_day(state, day)
            if first is not None and day >= first:
                process_day(state, first, day, calendar_days, record, today)
    if registration_error is not None:
        raise registration_error
    if kind in ("weekly", "monthly"):
        for key, dates in old.periods(kind, calendar_days, anchor + DAY, cutoff, today):
            old.rollup(kind, key, dates)
    if not record:
        return "unsigned: data monitoring only"
    if first is None:
        return "signed: awaiting first signal close"
    days = [d for d in days if d >= first]
    if kind == "weekly":
        for d in days:
            if (
                close_flags(calendar_days, d)[0]
                and not (
                    state / "forward-v1/days" / str(d) / "weekly_snapshot.csv"
                ).is_file()
            ):
                raise ValueError(f"缺少周末收盘截面 {d}")
    elif kind == "monthly":
        from forward_cb.monthly import render_month

        for key, through in monthly_ready(days, first, today, calendar_days):
            expected = [d for d in days if d.strftime("%Y-%m") == key]
            if not all(
                (state / "forward-v1/days" / str(d) / "meta.json").is_file()
                for d in expected
            ):
                raise ValueError(f"{key} 尚缺已完成的日账本")
            month = state / "forward-v1/months" / key

            def write(staged, through=through):
                render_month(state, first, through, staged)
                report_corrections(state, through.strftime("%Y-%m"), staged)
                (staged / "meta.json").write_text(
                    json.dumps(
                        {
                            "through": str(through),
                            "first": str(first),
                            "registration": record["revision"],
                        }
                    )
                    + "\n",
                    encoding="utf8",
                )

            atomic_dir(month, write)
            mark = state / "forward-v1/published" / (key + ".json")
            if not mark.exists():
                revision = publish(canonical, month, Path(key))
                mark.parent.mkdir(parents=True, exist_ok=True)
                mark.write_text(
                    json.dumps({"commit": revision}) + "\n", encoding="utf8"
                )
    return f"{kind}: through {cutoff}"


def alert(kind, detail):
    import smtplib
    from email.message import EmailMessage

    import requests

    print(f"ALERT quant-cb forward {kind}: {detail}", file=sys.stderr, flush=True)
    if key := os.getenv("FORWARD_SERVERCHAN_KEY"):
        response = requests.post(
            f"https://sctapi.ftqq.com/{key}.send",
            data={"title": f"quant-cb {kind} failed", "desp": detail},
            timeout=15,
        )
        response.raise_for_status()
        if response.json().get("code") != 0:
            raise RuntimeError("Server酱未接受告警")
    if recipient := os.getenv("FORWARD_ALERT_TO"):
        mail = EmailMessage()
        mail["To"], mail["From"], mail["Subject"] = (
            recipient,
            os.environ["FORWARD_ALERT_FROM"],
            f"quant-cb {kind} failed",
        )
        mail.set_content(detail)
        with smtplib.SMTP_SSL(
            os.environ["FORWARD_SMTP_HOST"],
            int(os.getenv("FORWARD_SMTP_PORT", "465")),
            timeout=15,
        ) as smtp:
            if user := os.getenv("FORWARD_SMTP_USER"):
                smtp.login(user, os.environ["FORWARD_SMTP_PASSWORD"])
            smtp.send_message(mail)


def main():
    import fcntl

    parser = argparse.ArgumentParser()
    parser.add_argument("kind", choices=["registration", "daily", "weekly", "monthly"])
    kind = parser.parse_args().kind
    state = Path(os.environ.get("QUANT_CB_STATE", "/var/lib/quant-cb"))
    root = state / "forward-v1"
    root.mkdir(parents=True, exist_ok=True)
    with (
        (root / ".lock").open("a") as lock,
        closing(sqlite3.connect(root / "operations.sqlite")) as db,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX)
        db.execute(
            "CREATE TABLE IF NOT EXISTS attempts(kind,requested_at,finished_at,status,detail)"
        )
        now = datetime.now(TZ)
        attempt = db.execute(
            "INSERT INTO attempts VALUES(?,?,NULL,'running',NULL)",
            (kind, now.isoformat()),
        ).lastrowid
        db.commit()
        status, msg = "interrupted", "task interrupted"
        try:
            msg = execute(kind, state, now)
            previous = db.execute(
                "select status from attempts where kind=? and rowid<? order by rowid desc limit 1",
                (kind, attempt),
            ).fetchone()
            if previous and previous[0] in ("failed", "running"):
                msg = "recovered: " + msg
            status = "ok"
            print(msg, flush=True)
        except Exception as exc:  # noqa: BLE001 -- record any failed job before systemd retries
            # Do not expose transport URLs, tokens, SMTP passwords or command arguments.
            msg = (
                f"{type(exc).__name__}: {exc}"
                if isinstance(exc, (ValueError, FileNotFoundError))
                else type(exc).__name__
            )
            if kind == "daily" and re.fullmatch(
                r"ValueError: \d{8} 日终估值尚未发布，保留原始行情并等待重试", msg
            ):
                status = "waiting"
                print(f"WAIT quant-cb forward daily: {msg}", flush=True)
                raise SystemExit(75) from None
            status = "failed"
            try:
                alert(kind, msg)
            except Exception as delivery:  # noqa: BLE001 -- retain the original job failure
                print(f"外部告警投递失败 {type(delivery).__name__}", file=sys.stderr)
            raise SystemExit(1) from None
        finally:
            db.execute(
                "update attempts set finished_at=?, status=?, detail=? where rowid=?",
                (datetime.now(TZ).isoformat(), status, msg, attempt),
            )
            db.commit()


if __name__ == "__main__":
    main()
