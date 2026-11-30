import time
from pathlib import Path

import yaml

from .provider import BOND_FIELDS, PROBES, Client
from .store import request_id


def settings():
    return yaml.safe_load(Path("config/data.yaml").read_text(encoding="utf8"))


def sync(store, cfg, since, until, refresh=False, *, audit_window=False):
    if audit_window:
        start, end = cfg.backtest.holdout_start, cfg.backtest.holdout_end
        if (since, until) != (start, end):
            raise ValueError("独立数据审计须使用配置中的完整验证区间")
    else:
        start, end = cfg.guard(since), cfg.guard(until)
    if start > end:
        raise ValueError("起始日期晚于结束日期")
    first, last = (d.strftime("%Y%m%d") for d in (start, end))
    client = Client()
    interval = settings()["request_interval"]
    missing = []

    def fetch(api, params, fields=""):
        # Static histories without an API date bound are clipped before database import.
        scope = (
            {**params, "snapshot_until": last}
            if not ({"trade_date", "end_date"} & params.keys())
            else params
        )
        key = request_id(api, scope, fields)
        if store.done(key) and not refresh:
            return
        frame = client.frame(api, params, fields)
        if api == "cb_call":
            from .announcements import COLUMNS

            frame = frame[COLUMNS[api]]
        store.put(api, frame, scope, fields, last)
        time.sleep(interval)

    # Cover history before first signal, including announcements on earlier listings.
    fetch("cb_basic", {}, PROBES["cb_basic"][1])
    basic = store.read("cb_basic", last)
    listed = basic[
        (basic.delist_date.isna() | (basic.delist_date >= first))
        & basic.ts_code.str.startswith(
            tuple(cfg.universe.sh_prefixes + cfg.universe.sz_prefixes)
        )
    ]
    issuers = sorted(listed.stk_code.dropna().unique())
    oldest = min(first, listed.list_date.min()) if len(listed) else first
    fetch("trade_cal", {"exchange": "SSE", "start_date": oldest, "end_date": last})
    cal = store.read("trade_cal", last)
    days = cal.loc[(cal.is_open == "1") & (cal.cal_date >= first), "cal_date"]
    for api in ("cb_call", "cb_share"):
        try:
            fetch(api, {"start_date": oldest, "end_date": last})
        except ValueError as exc:
            if "权限" not in str(exc):
                raise
            missing.append(f"{api}: {exc}")
    for flag in ("Y", "N"):
        fetch("index_member_all", {"is_new": flag})
    for index in (cfg.backtest.benchmark_index, settings()["equity_index"]):
        fetch("index_daily", {"ts_code": index, "start_date": first, "end_date": last})
    fetch("suspend_d", {"start_date": first, "end_date": last})
    fetch("namechange", {"start_date": "19900101", "end_date": last})
    for i, day in enumerate(days):
        fetch("cb_daily", {"trade_date": day}, BOND_FIELDS)
        if (i + 1) % 100 == 0:
            print(f"转债行情与停牌 {i + 1}/{len(days)}", flush=True)
    for i, code in enumerate(issuers):
        fetch(
            "daily",
            {"ts_code": code, "start_date": first, "end_date": last},
            "ts_code,trade_date,close,vol",
        )
        if (i + 1) % 100 == 0:
            print(f"正股资料 {i + 1}/{len(issuers)}", flush=True)
    for i in range(0, len(issuers), 8):
        fetch(
            "adj_factor",
            {
                "ts_code": ",".join(issuers[i : i + 8]),
                "start_date": first,
                "end_date": last,
            },
            "ts_code,trade_date,adj_factor",
        )
    codes = sorted(listed.ts_code)
    for i in range(0, len(codes), 40):
        fetch("cb_rating", {"ts_code": ",".join(codes[i : i + 40]), "end_date": last})
    return missing
