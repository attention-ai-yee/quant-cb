"""Descriptive weekly Rank IC of nine raw signals on the frozen eligible pool.

Run from the repository root. Uses archived development labels and the identical
single-bond outcome function for the later window. No portfolios or models.
"""

import json
from pathlib import Path

import numpy as np
import pandas as pd

from quant_cb.config import load
from quant_cb.model_features import _stock_history
from quant_cb.model_samples import development_labels
from quant_cb.pit import build, signal_days
from quant_cb.store import Store
from quant_cb.strategy import universe

FACTOR_NAMES = (
    "price",
    "premium",
    "bond_premium",
    "double_low",
    "stk_ret_20d",
    "stk_ret_60d",
    "stk_vol_60d",
    "remain_yi",
    "rating_num",
)
DEST = Path("docs/research")


def raw_signals(store, market, cfg, signals):
    sessions = market.sessions
    lookback = max(0, sessions.get_loc(signals[0]) - 60)
    stock = _stock_history(
        store, sessions[lookback : sessions.get_loc(signals[-1]) + 1]
    )
    rating = {name: i for i, name in enumerate(cfg.universe.rating_order, 1)}
    frames = {}
    for day in signals:
        pool = universe(market.slice(day), cfg)
        view = pool[pool.eligible]
        raw = pd.DataFrame(
            {
                "price": view.close,
                "premium": view.premium,
                "bond_premium": view.bond_over_rate,
                "double_low": view.score_A,
                "remain_yi": view.remain_yi,
                "rating_num": view.rating.map(rating),
            }
        )
        for field, history in stock.items():
            raw[field] = view.issuer.map(history.loc[day])
        frames[day] = raw.loc[:, FACTOR_NAMES]
    return pd.concat(frames, names=["day", "code"]).replace([np.inf, -np.inf], np.nan)


def weekly(frame, labels, signals):
    rows = []
    joint = frame.join(labels[["label"]], how="left")
    available = {d: g for d, g in joint.groupby(level="day")}
    for day in signals:
        group = available.get(day, joint.iloc[:0])
        for field in FACTOR_NAMES:
            pair = group[[field, "label"]].dropna()
            ic = np.nan
            reason = "ok"
            if len(pair) < 2:
                reason = "insufficient_pairs"
            elif pair.label.nunique() < 2:
                reason = "constant_label"
            elif pair[field].nunique() < 2:
                reason = "constant_signal"
            else:
                ranks = pair.rank(method="average")
                ic = ranks[field].corr(ranks.label)
            rows.append(
                (
                    day,
                    field,
                    len(group),
                    group.label.count(),
                    len(pair),
                    group[field].isna().sum(),
                    reason,
                    ic,
                )
            )
    return pd.DataFrame(
        rows,
        columns=[
            "day",
            "signal",
            "eligible",
            "labelled",
            "paired",
            "missing_signal",
            "status",
            "rank_ic",
        ],
    )


def period_stats(*, holdout):
    cfg = load()
    period = cfg.backtest
    if holdout:
        start, end = period.holdout_start, period.holdout_end
        root, ref = Path("data/window_audit"), Path("runs/holdout-v1/summary.json")
    else:
        start, end = period.dev_start, period.dev_end
        root, ref = (
            Path("data/revalidated_dev"),
            Path("runs/m5-development/summary.json"),
        )
    store = Store(root, read_only=True)
    try:
        market = build(store, cfg, end, holdout=holdout)
        if market.snapshot != json.loads(ref.read_text(encoding="utf8"))["data_hash"]:
            raise ValueError(f"Snapshot mismatch for {start}–{end}")
        days = market.sessions[market.sessions >= pd.Timestamp(start)]
        signals = pd.DatetimeIndex(
            sorted(signal_days(days, cfg.strategy.rebalance_freq))
        )
        frame = raw_signals(store, market, cfg, signals)
        if holdout:
            # The frozen label function calls the sample interval dev_start/dev_end.
            # Map these two local observation bounds only; keep the dataset, strategy,
            # execution, settlement and label logic unchanged.
            interval = period.model_copy(update={"dev_start": start, "dev_end": end})
            label_cfg = cfg.model_copy(update={"backtest": interval})
            labels = development_labels(market, label_cfg, frame)
        else:
            labels = pd.read_csv(
                "runs/m5-development/samples.csv",
                parse_dates=["day", "label_end"],
                index_col=["day", "code"],
            )
        if not frame.index.is_unique or not frame.index.sort_values().equals(
            labels.index.sort_values()
        ):
            raise ValueError("Frozen eligible rows do not match labels")
        if labels.label_end.max() > pd.Timestamp(end):
            raise ValueError("Label extends beyond its research window")
        return weekly(frame, labels, signals)
    finally:
        store.db.close()


def main():
    table = pd.concat(
        [period_stats(holdout=False), period_stats(holdout=True)], ignore_index=True
    )
    if table.duplicated(["day", "signal"]).any():
        raise ValueError("Duplicate observation")
    # The archived v1 comparator uses minus the raw double-low score.
    reference = pd.read_csv(
        "runs/m5-development/rank_ic.csv",
        usecols=["day", "v1"],
        parse_dates=["day"],
        index_col="day",
    )
    observed = table.loc[table.signal.eq("double_low")].set_index("day").rank_ic
    np.testing.assert_allclose(
        observed.loc[reference.index], -reference.v1, rtol=0, atol=1e-12, equal_nan=True
    )
    annual = table.groupby(
        [table.day.dt.year.rename("year"), "signal"], sort=False
    ).agg(
        signal_weeks=("day", "size"),
        valid_weeks=("rank_ic", "count"),
        positive_weeks=("rank_ic", lambda x: x.gt(0).sum()),
        mean_rank_ic=("rank_ic", "mean"),
        eligible_bond_weeks=("eligible", "sum"),
        labelled_bond_weeks=("labelled", "sum"),
        paired_bond_weeks=("paired", "sum"),
        missing_signal_bond_weeks=("missing_signal", "sum"),
    )
    annual["positive_share"] = annual.positive_weeks / annual.valid_weeks.where(
        annual.valid_weeks.gt(0)
    )
    DEST.mkdir(parents=True, exist_ok=True)
    table.to_csv(DEST / "signals-weekly.csv", index=False, lineterminator="\n")
    annual.to_csv(DEST / "signals-annual.csv", lineterminator="\n")


if __name__ == "__main__":
    main()
