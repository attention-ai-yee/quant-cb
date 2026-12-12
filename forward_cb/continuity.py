"""Audited same-API failover. Never synthesize prices or roll a stale quote forward."""

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import pandas as pd
import requests

from quant_cb.provider import Client

REQUIRED = (
    "trade_cal",
    "cb_basic",
    "cb_daily",
    "daily",
    "adj_factor",
    "index_daily",
    "cb_rating",
    "cb_share",
    "namechange",
    "suspend_d",
    "index_member_all",
)
TZ = ZoneInfo("Asia/Shanghai")


def key_for(api, params, fields):
    spec = json.dumps(
        [api, params, fields], ensure_ascii=True, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(spec.encode()).hexdigest()


def archived_calendar(state, params):
    if params.get("exchange") != "SSE":
        return None
    days = pd.date_range(params["start_date"], params["end_date"]).strftime("%Y%m%d")
    rows = {}
    for path in sorted(
        (Path(state) / "forward-inputs").glob("*/announced_calendar.parquet"),
        reverse=True,
    ):
        manifest = path.with_name("manifest.json")
        if not manifest.exists():
            continue
        receipt = json.loads(manifest.read_text(encoding="utf8"))
        if (
            receipt["day"] != path.parent.name
            or hashlib.sha256(path.read_bytes()).hexdigest()
            != receipt["files"][path.name]
        ):
            raise ValueError("备用日历原始文件摘要不符")
        frame = pd.read_parquet(path)
        if (
            frame.cal_date.duplicated().any()
            or not frame.is_open.astype(str).isin(["0", "1"]).all()
        ):
            raise ValueError("备用日历重复或无开闭市标志")
        for entry in frame.itertuples():
            if str(entry.cal_date) in days:
                rows.setdefault(str(entry.cal_date), int(entry.is_open))
        if len(rows) == len(days):
            return pd.DataFrame({"cal_date": days, "is_open": [rows[d] for d in days]})
    return None


def reviewed_frame(directory, day, api, params, fields):
    """A manually verified, exact-query export can supply a missing full response."""
    if day is None or api not in REQUIRED or directory is None:
        return None
    key = key_for(api, params, fields)
    path = Path(directory) / str(day) / api / key
    receipt = path / "manifest.json"
    if not receipt.is_file():
        return None
    doc = json.loads(receipt.read_text(encoding="utf8"))
    payload = path / "response.parquet"
    observed = datetime.fromisoformat(doc["observed_at"])
    sources = [urlparse(u) for u in doc["sources"]]
    if (
        doc["query_sha256"] != key
        or doc["day"] != str(day)
        or not doc.get("verified_by", "").strip()
        or doc.get("complete") is not True
        or doc.get("units") != "tushare"
        or observed.tzinfo is None
        or observed.astimezone(TZ).date() != day
        or observed > datetime.now(TZ)
        or len({u.hostname for u in sources if u.hostname and u.scheme == "https"}) < 2
        or payload.is_symlink()
        or receipt.is_symlink()
        or hashlib.sha256(payload.read_bytes()).hexdigest() != doc["response_sha256"]
    ):
        raise ValueError(f"{day} {api} 备用数据缺少双源、时点或完整性核验")
    frame = pd.read_parquet(payload)
    if (
        not frame.columns.is_unique
        or len(frame) != doc["rows"]
        or not set(filter(None, fields.split(","))) <= set(frame.columns)
        or (
            frame.empty
            and api not in {"namechange", "cb_rating", "cb_share", "suspend_d"}
        )
    ):
        raise ValueError(f"{day} {api} 备用数据字段或行数异常")
    return frame, hashlib.sha256(receipt.read_bytes()).hexdigest()


class TokenClient(Client):
    def __init__(self, token):
        self.token = token
        self.session = requests.Session()


class Provider:
    def __init__(self, state, primary=None, alternate=None, directory=None):
        self.state = state
        self.primary = primary
        self.alternate = alternate
        self.directory = directory or os.environ.get(
            "QUANT_CB_REVIEWED_FEED", "/etc/quant-cb/reviewed-feed"
        )
        self.begin(None)

    def begin(self, day):
        self.day = day
        self.log = []

    def frame(self, api, params, fields=""):
        try:
            if self.primary is None:
                self.primary = Client()
            return self.primary.frame(api, params, fields)
        except (ValueError, requests.RequestException, KeyError, TimeoutError) as exc:
            if api not in REQUIRED:
                raise
            problem = type(exc).__name__
        token = os.environ.get("TUSHARE_BACKUP_TOKEN")
        if (
            self.alternate is None
            and token
            and token != getattr(self.primary, "token", None)
        ):
            self.alternate = TokenClient(token)

        def note(source, evidence=None):
            record = dict(
                api=api,
                day=str(self.day),
                query_sha256=key_for(api, params, fields),
                problem=problem,
                source=source,
                receipt_sha256=evidence,
            )
            if source == "unavailable":
                record["query"] = {"params": params, "fields": fields}
            self.log.append(record)
            print(
                "provider-continuity " + json.dumps(record, sort_keys=True), flush=True
            )

        if self.alternate is not None:
            try:
                data = self.alternate.frame(api, params, fields)
            except (ValueError, requests.RequestException, KeyError, TimeoutError):
                pass
            else:
                note("tushare-backup")
                return data
        snapshot = reviewed_frame(self.directory, self.day, api, params, fields)
        if snapshot is not None:
            note("reviewed-export", snapshot[1])
            return snapshot[0]
        if api == "trade_cal":
            cal = archived_calendar(self.state, params)
            if cal is not None:
                note("sealed-calendar")
                return cal
        note("unavailable")
        raise ValueError(
            f"{self.day or 'calendar'} {api} 主备源不可用 {problem}，未封存"
        )
