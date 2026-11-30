"""Idempotent request cache and revision-safe DuckDB snapshot."""

import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path

import duckdb
import pandas as pd

from .corrections import corrected_bars

# Raw endpoint, PIT availability field, natural key. No current size or conversion price in basic.
TABLES = {
    "cb_basic": ("list_date", ["ts_code"]),
    "cb_contract": ("list_date", ["ts_code"]),
    "cb_session_check": ("trade_date", ["ts_code", "trade_date"]),
    "cb_daily_fix": ("trade_date", ["ts_code", "trade_date"]),
    "cb_daily_supplement": ("trade_date", ["ts_code", "trade_date"]),
    "cb_disclosure_clock": ("ann_date", ["ts_code", "ann_date", "is_call"]),
    "v1_retry_summary": ("asof", ["asof"]),
    "cb_daily": ("trade_date", ["ts_code", "trade_date"]),
    "trade_cal": ("cal_date", ["cal_date"]),
    "cb_call": ("ann_date", ["ts_code", "ann_date", "is_call"]),
    "cb_rating": (
        "ann_date",
        ["ts_code", "ann_date", "rating_com_name", "rating_type"],
    ),
    "cb_share": ("publish_date", ["ts_code", "publish_date", "end_date"]),
    "daily": ("trade_date", ["ts_code", "trade_date"]),
    "adj_factor": ("trade_date", ["ts_code", "trade_date"]),
    "suspend_d": ("trade_date", ["ts_code", "trade_date", "suspend_type"]),
    "namechange": ("ann_date", ["ts_code", "start_date", "name"]),
    "index_member_all": ("in_date", ["ts_code", "in_date", "l3_code"]),
    "index_daily": ("trade_date", ["ts_code", "trade_date"]),
    # Verified announcement imports: per bond/per payment or terminal event.
    "coupon": ("ann_date", ["ts_code", "record_date", "pay_date"]),
    "terminal": ("ann_date", ["ts_code", "event_date"]),
    "restructuring": ("ann_date", ["ts_code", "ann_date"]),
    "redemption_terms": ("ann_date", ["ts_code", "ann_date"]),
    "bond_halt": ("ann_date", ["ts_code", "ann_date", "event_date"]),
}


def request_id(api, params, fields):
    identity = json.dumps([api, params, fields], sort_keys=True)
    return hashlib.sha256(identity.encode()).hexdigest()


class Store:
    def __init__(self, root=Path("data"), *, read_only=False):
        self.root = Path(root)
        if not read_only:
            self.root.mkdir(parents=True, exist_ok=True)
        self.db = duckdb.connect(
            str(self.root / "quant_cb.duckdb"), read_only=read_only
        )
        if read_only:
            return
        self.db.execute(
            "create table if not exists requests (id varchar primary key, api varchar, params varchar, fetched_at varchar)"
        )

    def tables(self):
        return {row[0] for row in self.db.execute("show tables").fetchall()}

    def done(self, key):
        return (
            self.db.execute("select 1 from requests where id=?", [key]).fetchone()
            is not None
        )

    def put(self, api, frame, params, fields, until):
        available, keys = TABLES[api]
        key = request_id(api, params, fields)
        fetched = datetime.now(UTC).isoformat()
        raw = frame.copy()
        raw["fetched_at"] = fetched
        raw["request_params"] = json.dumps(params, ensure_ascii=False, sort_keys=True)
        path = self.root / "raw" / api / (key + ".parquet")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        raw.to_parquet(tmp, index=False)
        os.replace(tmp, path)
        df = frame.copy()
        if params.get("partial") and api == "cb_call" and "signal_asof" in df:
            df["available_date"] = (
                df.pop("signal_asof").fillna(df[available]).astype("string")
            )
            if df.available_date.lt(df[available]).any():
                raise ValueError("信号可用日早于实际公告日")
        else:
            df["available_date"] = df[available].astype("string")
        df = df[df.available_date.notna() & (df.available_date <= until)]
        df["fetched_at"] = fetched
        # Use explicit numeric types even when a first batch is entirely null.
        for col in df.columns:
            numeric = col in {
                "pre_close",
                "open",
                "high",
                "low",
                "close",
                "vol",
                "amount",
                "cb_value",
                "cb_over_rate",
                "bond_value",
                "bond_over_rate",
                "issue_size",
                "remain_size",
                "first_conv_price",
                "call_price_tax",
                "adj_factor",
                "gross",
                "settlement",
                "claim_per_bond",
                "cash_limit_yuan",
                "cash_per_bond_net",
                "cash_per_bond_estimate",
                "principal_per_bond",
                "interest_per_bond",
                "gross_per_bond",
                "par",
            }
            df[col] = (
                pd.to_numeric(df[col], errors="raise").astype("float64")
                if numeric
                else df[col].astype("string")
            )
        df = df.drop_duplicates(keys, keep="last")
        join = " and ".join(f't."{k}" is not distinct from s."{k}"' for k in keys)
        self.db.register("incoming", df)
        try:
            self.db.begin()
            self.db.execute(
                f'create table if not exists "{api}" as select * from incoming limit 0'
            )
            if api == "restructuring":
                for col in (
                    "cash_per_bond_estimate",
                    "principal_per_bond",
                    "interest_per_bond",
                ):
                    self.db.execute(
                        f"alter table restructuring add column if not exists {col} double"
                    )
                self.db.execute(
                    "alter table restructuring add column if not exists estimate_method varchar"
                )
            if params.get("ledger"):
                # A reviewed ledger declares complete coverage, including withdrawals.
                self.db.execute(
                    f'delete from "{api}" where available_date between ? and ?',
                    [params["start_date"], params["end_date"]],
                )
            self.db.execute(f'delete from "{api}" t using incoming s where {join}')
            self.db.execute(f'insert into "{api}" by name select * from incoming')
            self.db.execute(
                "insert or replace into requests values (?,?,?,?)",
                [
                    key,
                    api,
                    raw["request_params"].iloc[0] if len(raw) else json.dumps(params),
                    fetched,
                ],
            )
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        finally:
            self.db.unregister("incoming")

    def read(self, api, until, since=""):
        if api not in TABLES:
            raise ValueError(api)
        frame = self.db.execute(
            f'select * exclude(fetched_at) from "{api}" where available_date between ? and ? order by '
            + ",".join(f'"{key}"' for key in TABLES[api][1]),
            [since, until],
        ).df()
        if api == "restructuring":
            # A migrated table can have the two estimate columns at the end.
            # Keep the snapshot identical to one created from the same records.
            return frame.reindex(columns=sorted(frame.columns))
        if api != "cb_daily":
            return frame
        frame = corrected_bars(frame)
        if "cb_daily_supplement" in self.tables():
            extra = self.read("cb_daily_supplement", until, since)
            if not extra.empty:
                keys = TABLES[api][1]
                if not frame.merge(extra[keys], on=keys).empty:
                    raise ValueError("供应商现已补齐外部补录的券日，须复核两份行情")
                frame = pd.concat([frame, extra], ignore_index=True).sort_values(keys)
        if "cb_daily_fix" in self.tables() and not frame.empty:
            keys = TABLES[api][1]
            fixes = self.read("cb_daily_fix", until, since).set_index(keys)
            frame = frame.set_index(keys)
            for key, row in fixes.iterrows():
                if key not in frame.index:
                    raise ValueError(f"补行情找不到原始占位行 {key}")
                for field in ("open", "high", "low", "close", "vol", "amount"):
                    frame.loc[key, field] = row[field]
                for value, premium in (
                    ("cb_value", "cb_over_rate"),
                    ("bond_value", "bond_over_rate"),
                ):
                    base = frame.at[key, value]
                    if base > 0:
                        frame.loc[key, premium] = round((row.close / base - 1) * 100, 2)
            frame = frame.reset_index()
        return frame

    def snapshot(self, until):
        digest = hashlib.sha256()
        for api in sorted(self.tables() & TABLES.keys()):
            df = self.read(api, until)
            digest.update(api.encode())
            digest.update(
                df.to_csv(
                    index=False, lineterminator="\n", float_format="%.17g"
                ).encode()
            )
        # A covered interval with no call is a different input from an unknown interval.
        coverage = set()
        for api, raw in self.db.execute(
            "select api,params from requests where api in ('cb_call','terminal','coupon')"
        ).fetchall():
            params = json.loads(raw)
            start = params.get("start_date")
            end = params.get("end_date")
            if start and end and start <= until:
                coverage.add((api, start, min(end, until)))
        digest.update(json.dumps(sorted(coverage)).encode())
        if "coupon" not in self.tables() and "cb_basic" in self.tables():
            revisions = pd.read_csv("config/coupon_revisions.csv", dtype=str)
            dated = revisions[revisions.ann_date <= until]
            digest.update(dated.to_csv(index=False, lineterminator="\n").encode())
        return digest.hexdigest()
