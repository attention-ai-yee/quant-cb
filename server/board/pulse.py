"""Small allow-listed health feed. No access to credentials or arbitrary logs."""

import argparse
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

from forward_cb.state import active_state

TZ = ZoneInfo("Asia/Shanghai")
SERVICES = {
    "daily",
    "weekly",
    "monthly",
    "registration",
    "public-compare",
    "provider-health",
    "notice-backup",
    "public-quotes",
    "board",
    "observations",
    "result-notify",
    "reserve",
    "valuation-ready",
}
APIS = (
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


def read(p):
    return json.loads(p.read_text(encoding="utf8"))


def query(path, sql):
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=4)
    ) as db:
        return db.execute(sql).fetchall()


def publish(path, data):
    body = json.dumps(
        data, allow_nan=False, ensure_ascii=False, separators=(",", ":")
    ).encode()
    path.parent.mkdir(exist_ok=True, parents=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        staged.write(body)
        staged.flush()
        os.fsync(staged.fileno())
    try:
        os.chmod(staged.name, 0o640)
        os.replace(staged.name, path)
    finally:
        Path(staged.name).unlink(missing_ok=True)


def snapshot(base):
    canonical = base / "quant-cb"
    active = active_state(canonical)
    revision = "original" if active == canonical else active.parent.name
    history = sorted((active / "forward-v1/days").glob("*/meta.json"))
    through = history[-1].parent.name
    health = sorted((base / "quant-cb-provider-health/checks").glob("*.json"))
    provider = read(health[-1]) if health else {}
    status = base / "quant-cb-observations/status.json"
    audit = read(status) if status.is_file() else {}
    incidents = base / "quant-cb-incidents/queue.sqlite"
    outbox = base / "quant-cb-result-notifications/receipts.sqlite"
    problems = [
        r[0] if r[0] in SERVICES else "other"
        for r in query(incidents, "SELECT job FROM incident")
    ]
    failures = query(outbox, "SELECT COUNT(*) FROM failures")[0][0]
    pending = query(incidents, "SELECT COUNT(*) FROM queue")[0][0]
    sent = query(outbox, "SELECT MAX(at) FROM sent WHERE key LIKE '%#%'")[0][0]
    operations = query(
        canonical / "forward-v1/operations.sqlite",
        "SELECT kind,requested_at,status FROM attempts WHERE rowid IN (SELECT MAX(rowid) FROM attempts GROUP BY kind) ORDER BY kind",
    )
    jobs = [
        {
            "kind": k,
            "at": t,
            "status": s
            if s in {"running", "failed", "ok", "skipped", "waiting"}
            else "unknown",
        }
        for k, t, s in operations
        if k in SERVICES
    ]
    public = base / "quant-cb-public-quotes"
    faults = public / "latest-faults.json"
    matches = []
    primary = read(active / "forward-inputs" / through / "manifest.json")["files"][
        "cb_daily.parquet"
    ]
    for path in (public / "reconciled-v1" / through).glob("*/*/result.json"):
        item = read(path)
        if item["hashes"]["bars"] == primary:
            matches.append(
                {
                    "passed": bool(item["passed"]),
                    "count": int(item["seven_price_vol_amount_all_agree"]),
                    "traded": int(item["scoped_traded"]),
                }
            )
    reserve = base / "quant-cb-reserve/latest.json"
    backup = read(reserve) if reserve.is_file() else {}
    alt = {
        k: bool(backup[k])
        for k in (
            "ready",
            "equities_ready",
            "bonds_ready",
            "indices_ready",
            "retrospective",
        )
        if k in backup
    }
    for k in (
        "date",
        "at",
        "bonds",
        "equities",
        "indices",
        "divergences",
        "verified",
        "suspended",
        "required",
        "excluded",
    ):
        if k in backup:
            alt[k] = backup[k]
    return {
        "version": 1,
        "at": datetime.now(TZ).isoformat(timespec="seconds"),
        "through": through,
        "revision": revision,
        "jobs": jobs,
        "probe": provider.get("at"),
        "estimated": provider.get("estimated_expiry"),
        "apis": {k: provider.get("checks", {}).get(k) == "正常" for k in APIS},
        "alternate": sum(provider.get("alternate", {}).get(k) == "正常" for k in APIS),
        "pending": len(list((base / "quant-cb-valuation-wait").glob("*.pending"))),
        "incidents": problems,
        "sendErrors": failures,
        "queued": pending,
        "lastSent": sent,
        "matched": matches,
        "publicFailures": len(read(faults)) if faults.exists() else 0,
        "auditErrors": len(audit.get("errors", [])),
        "reserve": alt,
    }


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, default=Path("/var/lib"))
    parser.add_argument("--output", type=Path, default=Path("/var/lib/quant-cb-board"))
    options = parser.parse_args()
    publish(options.output / "health.json", snapshot(options.base))


if __name__ == "__main__":
    cli()
