"""Descriptive price IC decay for the design's historical engineering check."""

from pathlib import Path

import pandas as pd

from quant_cb.config import load
from quant_cb.pit import build, signal_days
from quant_cb.store import Store

from .models import SNAPSHOT, bounded_config, weekly_ic, weekly_snapshot


def main():
    cfg = load()
    end = cfg.backtest.holdout_end
    bound = bounded_config(cfg, end)
    store = Store(Path("data/window_audit"), read_only=True)
    try:
        market = build(store, bound, end)
        if market.snapshot != SNAPSHOT:
            raise ValueError("Unexpected input snapshot")
        days = market.sessions[market.sessions >= pd.Timestamp(cfg.backtest.dev_start)]
        weeks = pd.DatetimeIndex(sorted(signal_days(days, "weekly")))
        snaps = pd.concat(
            [weekly_snapshot(market, cfg, day)[["price_score"]] for day in weeks]
        )
        result = weekly_ic(market, cfg, snaps, weeks)
        summary = result.groupby("horizon").agg(
            signal_weeks=("day", "size"),
            valid_weeks=("rank_ic", "count"),
            mean_ic=("rank_ic", "mean"),
            positive_weeks=("rank_ic", lambda s: s.gt(0).sum()),
            measured_bond_weeks=("pairs", "sum"),
        )
        summary["positive_share"] = summary.positive_weeks / summary.valid_weeks
        out = Path("docs/forward")
        result.to_csv(out / "price-ic-weekly.csv", index=False, lineterminator="\n")
        summary.to_csv(out / "price-ic-by-week.csv", lineterminator="\n")
        print(summary.to_string())
    finally:
        store.db.close()


if __name__ == "__main__":
    main()
