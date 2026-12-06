"""Defer weekly validation only for outstanding daily valuations."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from valuation_ready import STATE, PENDING, oldest_unsealed


def check(state, pending):
    day = oldest_unsealed(state, pending)
    if day is None:
        return 0
    (pending / "weekly-deferred").touch(exist_ok=True)
    print(f"Weekly check waiting for daily input {day}.", flush=True)
    return 1


if __name__ == "__main__":
    try:
        result = check(STATE, PENDING)
    except Exception as error:
        print(f"Weekly readiness check failed: {type(error).__name__}", file=sys.stderr)
        result = 255
    raise SystemExit(result)
