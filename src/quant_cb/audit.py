import json
from pathlib import Path

import numpy as np
import pandas as pd

from .announcements import coupon_inputs
from .strategy import instrument_mask
from .sync import settings
from .v1_rules import disclosure_days


def covers(store, api, lo, hi, ledger=False):
    entries = store.db.execute(
        "select params from requests where api=?", [api]
    ).fetchall()
    spans = []
    for (raw,) in entries:
        p = json.loads(raw)
        if (
            p.get("start_date")
            and p.get("end_date")
            and (not ledger or p.get("ledger"))
        ):
            spans.append((p["start_date"], p["end_date"]))
    cursor = pd.Timestamp(lo)
    for start, end in sorted(spans):
        if pd.Timestamp(start) > cursor:
            break
        cursor = max(cursor, pd.Timestamp(end) + pd.DateOffset(days=1))
    return cursor > pd.Timestamp(hi)


def audit(store, cfg, path=Path("docs/data_audit.md"), *, window=None):
    p = cfg.backtest
    bounds = window or (p.data_start, cfg.guard(p.dev_end))
    if window and bounds != (p.holdout_start, p.holdout_end):
        raise ValueError("独立审计仅接受配置中的完整区间")
    start, end = (day.strftime("%Y%m%d") for day in bounds)
    rules = settings()
    tables = store.tables()

    def get(api):
        since = (
            start
            if window
            and api
            in {
                "cb_daily",
                "index_daily",
                "daily",
                "adj_factor",
                "suspend_d",
                "cb_session_check",
                "cb_call",
                "cb_disclosure_clock",
            }
            else ""
        )
        return store.read(api, end, since) if api in tables else pd.DataFrame()

    bars, basic, cal, call, coupon = (
        get(t) for t in ["cb_daily", "cb_basic", "trade_cal", "cb_call", "coupon"]
    )
    checks = {}
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    sessions = (
        set(
            cal.loc[
                (cal.is_open.astype(str) == "1") & (cal.cal_date >= start), "cal_date"
            ]
        )
        if len(cal)
        else set()
    )
    active = bars[bars.vol > 0].copy() if len(bars) else bars
    missing_days = sessions - set(active.trade_date) if len(active) else sessions
    # These checks concern the instrument universe in section 4, before any
    # price, liquidity, rating or trading-day filters. Keep all raw exceptions.
    prefixes = tuple(cfg.universe.sh_prefixes + cfg.universe.sz_prefixes)
    scoped_codes = None
    if len(basic):
        scoped_codes = set(basic.loc[instrument_mask(basic, cfg.universe), "ts_code"])
    if len(active):
        prefix_match = active.ts_code.str.startswith(prefixes)
        in_scope = (
            active.ts_code.isin(scoped_codes)
            if scoped_codes is not None
            else prefix_match
        )
        vwap = active.amount * 10000 / (active.vol * cfg.execution.lot_bonds)
        bad = ~vwap.between(
            active.low * (1 - rules["vwap_tolerance"]),
            active.high * (1 + rules["vwap_tolerance"]),
        )
        checks["A1"] = (
            in_scope.any() and not (bad & in_scope).any(),
            f"策略券种成交均价超限 {(bad & in_scope).sum()} / {in_scope.sum()}，全表 {bad.sum()} / {len(active)}",
        )
        if bad.any():
            active.loc[bad].assign(implied_vwap=vwap[bad]).to_csv(
                path.with_suffix(".units.csv"), index=False
            )
        diff = (
            active.cb_over_rate
            - (active.close / active.cb_value.where(active.cb_value > 0) - 1) * 100
        ).abs()
        bad_premium = diff > rules["premium_tolerance_pp"]
        checks["A4"] = (
            diff[in_scope].notna().any()
            and bad_premium[in_scope].sum() / max(diff[in_scope].count(), 1)
            < rules["premium_bad_share"],
            f"策略券种溢价率超限 {(bad_premium & in_scope).sum()} / {diff[in_scope].count()}，全表 {bad_premium.sum()} / {diff.count()}，全表缺少对照 {diff.isna().sum()}",
        )
        if bad_premium.any():
            active.loc[bad_premium].assign(diff_pp=diff[bad_premium]).to_csv(
                path.with_suffix(".premium.csv"), index=False
            )
    counts = (
        active.groupby("trade_date").ts_code.nunique()
        if len(active)
        else pd.Series(dtype=int)
    )
    if len(counts):
        from matplotlib.figure import Figure

        fig = Figure(figsize=(8, 3))
        ax = fig.subplots()
        ax.plot(pd.to_datetime(counts.index), counts)
        ax.set_ylabel("Traded bonds")
        fig.tight_layout()
        fig.savefig(path.with_suffix(".coverage.png"))
    benchmark = get("index_daily")
    bench_ok = not benchmark.empty and all(
        not sessions - set(benchmark.loc[benchmark.ts_code == code, "trade_date"])
        for code in (p.benchmark_index, rules["equity_index"])
    )
    # Detect a calendar that is itself truncated by requiring the request coverage.
    cal_ok = covers(store, "trade_cal", start, end)
    daily_change = counts.sort_index().pct_change().dropna()
    biggest_drop = (
        f"{daily_change.idxmin()} {daily_change.min():.2%}"
        if len(daily_change)
        else "无连续观测"
    )
    checks["A2"] = (
        bool(sessions) and not missing_days and cal_ok and bench_ok,
        f"交易日 {len(sessions)}，整日无成交数据 {len(missing_days)}，双指数覆盖 {bench_ok}，成交券数最大单日降幅 {biggest_drop}。",
    )
    dead = (
        basic.loc[basic.delist_date.between(start, end), "ts_code"]
        if len(basic)
        else []
    )
    has_dead = set(dead) & set(active.ts_code) if len(active) else set()
    unknown_bonds = (
        (set(active.loc[prefix_match, "ts_code"]) - set(basic.ts_code))
        if len(active) and len(basic)
        else set()
    )
    checks["A3"] = (
        bool(has_dead) and not unknown_bonds,
        f"开发期退市且保留行情 {len(has_dead)} 只，行情中缺少基础信息的白名单券 {len(unknown_bonds)} 只；留出期案例尚未检查",
    )
    if window:
        ref = (
            bars.loc[
                (bars.ts_code == "110072.SH") & (bars.trade_date == "20240621"), "close"
            ]
            if len(bars)
            else []
        )
        close = float(ref.iloc[0]) if len(ref) == 1 else None
        checks["A3"] = (
            bool(has_dead)
            and not unknown_bonds
            and close is not None
            and abs(close - 57.54) <= 0.005,
            f"区间内退市且保留行情 {len(has_dead)} 只，缺基础信息 {len(unknown_bonds)} 只；广汇转债 2024-06-21 收盘 {close} 元，设计文档参考 57.54 元",
        )
        reference_count = int(counts.get("20240624", 0))
        checks["A2"] = (
            checks["A2"][0] and reference_count == 533,
            checks["A2"][1]
            + f" 2024-06-24 全表成交 {reference_count} 只，设计文档参考 533 只。",
        )
    impl = (
        call[call.is_call.isin(cfg.risk_events.exit_on_call_status + ["公告强赎"])]
        if len(call)
        else call
    )
    known = impl.dropna(subset=["call_date"]) if len(impl) else impl
    ambiguous = (
        int((call.groupby(["ts_code", "available_date"]).is_call.nunique() > 1).sum())
        if len(call)
        else 0
    )
    unmapped = (
        sorted(
            set(call.is_call.dropna())
            - set(
                cfg.universe.block_new_on_call_status
                + cfg.universe.clear_on_call_status
                + ["公告强赎"]
            )
        )
        if len(call)
        else []
    )
    verified_calls = 0
    if len(known) and len(active):
        last_trade = active.groupby("ts_code").trade_date.max()
        verified_calls = int(
            (
                (known.ann_date < known.ts_code.map(last_trade))
                & (known.ann_date <= known.call_date)
            ).sum()
        )
    contracts = get("cb_contract")
    expected = set()
    if len(basic) and scoped_codes:
        expected = set(
            basic.loc[
                basic.ts_code.isin(scoped_codes)
                & (basic.delist_date.isna() | basic.delist_date.ge(start)),
                "ts_code",
            ]
        )
    contract_ok = (
        set(
            contracts.loc[
                contracts.conv_start_date.notna()
                & contracts.conv_end_date.ge(contracts.conv_start_date)
                & contracts.par.gt(0),
                "ts_code",
            ]
        )
        if len(contracts)
        else set()
    )
    clocks = get("cb_disclosure_clock")
    decisions = disclosure_days(call, cfg.announcement_lag_days, clocks)
    if len(decisions):
        decisions = decisions[
            decisions.is_call.isin(
                cfg.risk_events.exit_on_call_status + cfg.universe.clear_on_call_status
            )
        ]
        ambiguous = int(
            (
                decisions.groupby(["ts_code", "available_date"]).is_call.nunique() > 1
            ).sum()
        )
    checks["A5"] = (
        bool(expected)
        and expected <= contract_ok
        and verified_calls > 0
        and not ambiguous
        and not unmapped,
        f"发行条款及转股期覆盖 {len(expected & contract_ok)}/{len(expected)} 只，实施与不强赎按披露入账，缺失预警按行情计算。已知结算日且公告早于最后成交日 {verified_calls} 条，同日决定冲突 {ambiguous} 组，未映射状态 {unmapped}",
    )
    if window:
        cases = []
        for name, code, month in (
            ("盈峰转债", "127024.SZ", "202605"),
            ("富春转债", "111005.SH", "202605"),
            ("银微转债", "118011.SH", "202607"),
        ):
            last = (
                active.loc[active.ts_code.eq(code), "trade_date"].max()
                if len(active)
                else None
            )
            days = (
                impl.loc[
                    impl.ts_code.eq(code)
                    & impl.is_call.isin(["公告实施强赎", "公告强赎"]),
                    "ann_date",
                ]
                if len(impl)
                else pd.Series(dtype=str)
            )
            valid = (
                days[days.lt(last)]
                if isinstance(last, str) and last.startswith(month)
                else days.iloc[:0]
            )
            cases.append((name, valid.min() if len(valid) else None, last))
        checks["A5"] = (
            checks["A5"][0] and all(row[1] is not None for row in cases),
            checks["A5"][1]
            + "。实施披露/最后成交 "
            + "，".join(f"{n} {d}/{last}" for n, d, last in cases),
        )
    coupon, coupon_source = coupon_inputs(store, basic, cal, end)
    samples = []
    if len(coupon) and len(bars):
        px = bars.set_index(["ts_code", "trade_date"])
        for r in coupon.itertuples():
            rec, pay = (r.ts_code, r.record_date), (r.ts_code, r.pay_date)
            if (
                start <= r.record_date <= r.pay_date <= end
                and rec in px.index
                and pay in px.index
            ):
                actual = px.at[rec, "close"] - px.at[pay, "pre_close"]
                samples.append(
                    {
                        "code": r.ts_code,
                        "record": r.record_date,
                        "pay": r.pay_date,
                        "gross": r.gross,
                        "reference_change": actual,
                    }
                )
    sample_size = rules["coupon_sample_size"]
    sample = pd.DataFrame(samples)
    ex_matches = 0
    if len(sample):
        # Choose the sample before looking at price agreement, spread across the period.
        sample = sample.sort_values(["pay", "code"])
        if scoped_codes is not None:
            sample = sample[sample.code.isin(scoped_codes)]
        sample.assign(
            matched=np.isclose(sample.reference_change, sample.gross, atol=0.001)
        ).to_csv(path.with_suffix(".all-coupons.csv"), index=False)
        sample = sample.iloc[
            np.linspace(0, len(sample) - 1, min(len(sample), sample_size), dtype=int)
        ].copy()
        sample["matched"] = np.isclose(
            sample.reference_change, sample.gross, atol=0.001
        )
        ex_matches = int(sample.matched.sum())
        sample.to_csv(path.with_suffix(".coupons.csv"), index=False)
    schedule_covered = covers(store, "coupon", start, end, True)
    if coupon_source == "发行条款推算":
        scoped = basic[
            basic.ts_code.str.startswith(
                tuple(cfg.universe.sh_prefixes + cfg.universe.sz_prefixes)
            )
            & (basic.delist_date.isna() | (basic.delist_date >= start))
        ]
        schedule_covered = (
            not scoped.empty
            and scoped.rate_clause.str.contains("票面利率", na=False).all()
        )
    checks["A6"] = (
        schedule_covered and ex_matches >= sample_size,
        f"{coupon_source}，资料覆盖 {schedule_covered}，预先等距抽样 {len(sample)} 次，除息参考价吻合 {ex_matches} 次，要求 {sample_size} 次",
    )
    missing_rates = {}
    for table in sorted(
        tables
        & {
            "cb_daily",
            "cb_basic",
            "daily",
            "cb_rating",
            "cb_share",
            "cb_call",
            "index_member_all",
            "namechange",
            "coupon",
            "terminal",
            "bond_halt",
            "suspend_d",
            "index_daily",
            "trade_cal",
            "adj_factor",
        }
    ):
        data = get(table)
        missing_rates[table] = {
            c: round(float(v), 4) for c, v in data.isna().mean().dropna().items()
        }
    required = {
        "cb_daily",
        "cb_basic",
        "daily",
        "cb_rating",
        "cb_share",
        "namechange",
        "index_member_all",
        "suspend_d",
    }
    expected_bonds = set()
    issuers = set()
    if len(basic):
        traded = basic[
            basic.ts_code.str.startswith(
                tuple(cfg.universe.sh_prefixes + cfg.universe.sz_prefixes)
            )
            & (basic.delist_date.isna() | (basic.delist_date >= start))
        ]
        expected_bonds = set(traded.ts_code)
        issuers = set(traded.stk_code.dropna())
    queried = {"daily": set(), "cb_rating": set()}
    for api, raw in store.db.execute(
        "select api,params from requests where api in ('daily','cb_rating')"
    ).fetchall():
        params = json.loads(raw)
        if (
            params.get("end_date", "") >= end
            and params.get("start_date", start) <= start
        ):
            queried[api].update(params.get("ts_code", "").split(","))
    missing_stocks = len(issuers - queried["daily"])
    missing_ratings = len(expected_bonds - queried["cb_rating"])
    available = {
        k for k in required if k in tables and (k == "suspend_d" or len(get(k)))
    }
    bad_price = 0
    if len(active):
        nonpositive = ~active[["open", "high", "low", "close"]].gt(0).all(axis=1)
        bad_price = int((nonpositive & in_scope).sum())
        listed = (
            active.ts_code.map(basic.set_index("ts_code").list_date)
            if len(basic)
            else None
        )
        large = (
            active.close / active.pre_close - 1
        ).abs() > cfg.execution.price_limit_pct + 1e-6
        anomalies = active[nonpositive | (large & (active.trade_date != listed))]
        anomalies.to_csv(path.with_suffix(".prices.csv"), index=False)
    unresolved = set()
    evidence = get("cb_session_check")
    if sessions and expected:
        actual = set(zip(active.ts_code, active.trade_date))
        halts = get("bond_halt")
        starts = (
            set()
            if not len(halts)
            else set(
                halts.loc[
                    halts.action.isin(["stop", "suspend"]), ["ts_code", "event_date"]
                ].itertuples(index=False, name=None)
            )
        )
        confirmed = (
            set(
                evidence.loc[
                    evidence.kind.isin(["structured_stop", "two_sources_no_trade"]),
                    ["ts_code", "trade_date"],
                ].itertuples(index=False, name=None)
            )
            if len(evidence)
            else set()
        )
        calendar = sorted(sessions)
        for r in basic[basic.ts_code.isin(expected)].itertuples():
            known_gap = False
            for day in calendar:
                if day < r.list_date or (
                    pd.notna(r.delist_date) and day > r.delist_date
                ):
                    continue
                key = (r.ts_code, day)
                if key in actual:
                    known_gap = False
                elif key in starts:
                    known_gap = True
                elif not known_gap and key not in confirmed:
                    unresolved.add(key)
    scope_ok = bool(expected and sessions) and not unresolved
    if window:
        pd.DataFrame(sorted(unresolved), columns=["ts_code", "trade_date"]).to_csv(
            path.with_suffix(".unresolved.csv"), index=False
        )
    checks["A7"] = (
        available == required
        and bad_price == 0
        and scope_ok
        and not missing_stocks
        and not missing_ratings,
        f"缺表 {sorted(required - available)}，未覆盖的正股/评级查询 {missing_stocks}/{missing_ratings}，策略券种成交行非正价格 {bad_price}，无成交且无停牌记录或双源证据的券日 {len(unresolved)}。",
    )
    digest = store.snapshot(end)
    checks["A8"] = (bool(tables - {"requests"}), digest)
    if window:
        from .store import TABLES

        inventory = []
        for table in sorted(tables & TABLES.keys()):
            row = store.db.execute(
                f'select count(*),min(available_date),max(available_date) from "{table}" where available_date<=?',
                [end],
            ).fetchone()
            inventory.append((table, *row))
        pd.DataFrame(
            inventory, columns=["table", "rows", "first_available", "last_available"]
        ).to_csv(path.with_suffix(".inventory.csv"), index=False)
        checks["A8"] = (
            bool(sessions)
            and start in sessions
            and end in sessions
            and not missing_days,
            digest,
        )
    for k in ("A1", "A4"):
        checks.setdefault(k, (False, "缺少有效行情"))
    lines = [
        "# 独立数据审计 A1–A8" if window else "# 开发期数据审计",
        "",
        f"区间 {start} 至 {end}。",
        f"{'核验后行情' if window else '原始行情'} {len(bars):,} 行，有成交 {len(active):,} 行。",
        "",
        "| 检查 | 结果 | 证据 |",
        "|---|---|---|",
    ]
    for k, (ok, detail) in sorted(checks.items()):
        lines.append(f"| {k} | {'PASS' if ok else 'BLOCKED'} | {detail} |")
    if window:
        lines += [
            "",
            (
                "A1–A7 检查新增区间。A8 对独立库中截至截止日的全部规范化数据、覆盖记录和适用票息修订计算 SHA-256，包含开发期历史。"
                f"[逐表行数和日期范围]({path.with_suffix('.inventory.csv').name})。A8 记录版本，数据缺口按相应检查项披露。"
            ),
        ]
        if path.parent.resolve() == Path("docs").resolve():
            lines += [
                "",
                (
                    "[A1 和 A4 逐项复核](presign/window_quote_exceptions.md) · "
                    "[A5 公告与条款核验](presign/window_events.md) · "
                    "[A7 缺行情和停牌核验](presign/window_gap_summary.md)"
                ),
            ]
    lines += [
        "",
        "## 行情覆盖",
        "",
        "![每日数量](" + path.with_suffix(".coverage.png").name + ")"
        if len(counts)
        else "无行情",
        "",
        "各项明细与本报告同目录，文件后缀分别为 .units.csv（成交单位）、.premium.csv（溢价差异）、.prices.csv（异常价格）、.coupons.csv（除息抽样）。",
        "",
        "## 字段缺失率",
        "",
        "```json",
        json.dumps(missing_rates, ensure_ascii=False, indent=2),
        "```",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf8")
    return checks
