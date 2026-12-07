"""systemd condition. Wake the signed daily runner when primary closing valuations arrive."""
import json
import re
import sys
from datetime import date
from pathlib import Path


STATE = Path("/var/lib/quant-cb")
PENDING = Path("/var/lib/quant-cb-valuation-wait")
VALUES = ("cb_value", "cb_over_rate", "bond_value", "bond_over_rate")


def oldest_unsealed(state, pending):
    pointer = state / "forward-v1/active.json"
    if pointer.is_file():
        correction = json.loads(pointer.read_text())["id"]
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", correction):
            raise ValueError("Invalid correction id")
        state = state / "forward-v1/corrections" / correction / "state"
    for marker in sorted(pending.glob("????-??-??.pending")):
        day = date.fromisoformat(marker.stem)
        if not (state / "forward-inputs" / day.isoformat() / "manifest.json").is_file():
            return day
    return None


def ready(day, read):
    import numpy as np
    stamp = day.strftime("%Y%m%d")
    raw = read("cb_daily", {"trade_date": stamp}, "ts_code,trade_date,vol," + ",".join(VALUES))
    if raw.empty:
        print(f"{day} official daily response empty", flush=True)
        return False
    if not raw.trade_date.astype(str).eq(stamp).all() or not raw.ts_code.is_unique:
        raise ValueError("Unexpected trading date or duplicate instrument")
    traded = raw.loc[raw.vol.gt(0), list(VALUES)]
    counts = np.isfinite(traded.astype(float)).sum()
    print(f"{day} traded={len(traded)} " + " ".join(f"{k}={v}" for k,v in counts.items()), flush=True)
    # The runner rereads the whole batch and checks original prices, codes and volumes before sealing.
    return bool(len(traded) and counts.eq(len(traded)).all())


def main():
    day = oldest_unsealed(STATE, PENDING)
    if day is None:
        return 1  # An ExecCondition exit of 1 skips the daily run.
    sys.path.insert(0, "/opt/quant-cb/project/src")
    from quant_cb.provider import Client
    return 0 if ready(day, Client().frame) else 1


if __name__ == "__main__":
    try:
        result = main()
    except Exception as exc:
        print(f"Primary data readiness check failed: {type(exc).__name__}", file=sys.stderr)
        result = 255  # Surface transport and parsing faults in the probe service journal.
    raise SystemExit(result)
