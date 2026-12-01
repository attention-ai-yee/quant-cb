"""Frozen phase-two model, admission evidence, and point-in-time scores."""

import hashlib
import json
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

from quant_cb.model_features import features
from quant_cb.model_samples import development_labels
from quant_cb.model_v2 import model_digest
from quant_cb.strategy import universe

MODEL_DIR = Path("artifacts/forward/c3")
EVALUATION = Path("runs/v2-ic/summary.json")
SPEC = "51249b88507619f6e033c1885ad67f703f04578b34c951926e66c01ee88ce7a8"
SNAPSHOT = "43c2a1ab019241c50ddff386f915b306964ca58b0ff2a369c90b6d77fa38da85"


def sha256_file(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def admission(path=EVALUATION):
    result = json.loads(path.read_text(encoding="utf8"))
    if result["model_config_sha256"] != SPEC or result["holdout_snapshot"] != SNAPSHOT:
        raise ValueError("Unexpected v2 model specification or evaluation snapshot")
    ic = result["overall"]["mean_rank_ic"]
    positive = result["overall"]["positive_share"]
    included = bool(
        ic is not None and positive is not None and ic >= 0.03 and positive >= 0.55
    )
    if included != result["both_pass"]:
        raise ValueError(
            "Recorded evaluation verdict conflicts with unrounded IC evidence"
        )
    return {
        "included": included,
        "mean_rank_ic": ic,
        "positive_share": positive,
        "evaluation_sha256": sha256_file(path),
        "model_config_sha256": SPEC,
    }


def bounded_config(cfg, end):
    # The frozen feature/label functions use dev_end as their read cutoff.
    bounds = cfg.backtest.model_copy(update={"dev_end": pd.Timestamp(end).date()})
    return cfg.model_copy(update={"backtest": bounds})


def predict_frame(frame, cfg):
    if not admission()["included"]:
        raise ValueError("C3 was not admitted")
    meta = json.loads((MODEL_DIR / "training.json").read_text(encoding="utf8"))
    model_file = MODEL_DIR / "model.txt"
    if (
        meta["model_config_sha256"] != model_digest(cfg.model_v2)
        or meta["model_config_sha256"] != SPEC
        or meta["snapshot_sha256"] != SNAPSHOT
        or sha256_file(model_file) != meta["model_sha256"]
        or list(frame.columns) != meta["features"]
    ):
        raise ValueError("Forward model/feature identity mismatch")
    if frame.empty:
        return pd.Series(dtype=float, index=frame.index, name="prediction")
    booster = lgb.Booster(model_file=str(model_file))
    values = booster.predict(frame, num_threads=1)
    if not np.isfinite(values).all():
        raise ValueError("Non-finite C3 prediction")
    return pd.Series(values, index=frame.index, name="prediction")


def score_dates(store, market, cfg, dates):
    dates = pd.DatetimeIndex(dates).sort_values()
    if dates.empty:
        return pd.Series(
            dtype=float,
            index=pd.MultiIndex.from_arrays([[], []], names=["day", "code"]),
            name="prediction",
        )
    eligible, _, retention = features(
        store, market, bounded_config(cfg, dates[-1]), dates
    )
    return predict_frame(
        pd.concat([eligible, retention], verify_integrity=True).sort_index(), cfg
    )


def weekly_snapshot(market, cfg, day, predictions=None):
    day = pd.Timestamp(day)
    pool = universe(market.slice(day), cfg)
    pool = pool.loc[pool.eligible]
    snap = pd.DataFrame(
        {
            "close": pool.close,
            "premium": pool.premium,
            "price_score": -pool.close,
            "double_low_score": -pool.score_A,
            "premium_score": -pool.premium,
        }
    )
    snap = pd.concat({day: snap}, names=["day", "code"])
    if predictions is not None:
        snap["model_score"] = predictions.reindex(snap.index)
        if not np.isfinite(snap.model_score).all():
            raise ValueError("Eligible weekly snapshot lacks a C3 score")
    return snap


def weekly_ic(market, cfg, snapshots, completed_week_ends, price_horizons=(1, 2, 3, 4)):
    """Use week h's standalone executable return for the original signal-day pool.

    A bond doesn't have to remain eligible in weeks 2–4. Restrict the outcome
    window to a target exit signal already followed by an observed session.
    Later data can resolve delayed exits; only currently observable returns enter.
    """
    columns = ["day", "signal", "horizon", "eligible", "pairs", "rank_ic"]
    if snapshots.empty:
        return pd.DataFrame(columns=columns)
    if list(snapshots.index.names) != ["day", "code"] or not snapshots.index.is_unique:
        raise ValueError("Snapshots need unique (day,code) identifiers")
    weeks = pd.DatetimeIndex(completed_week_ends).sort_values()
    if not weeks.is_unique or not weeks.isin(market.sessions).all():
        raise ValueError("Invalid completed weekly signal dates")
    signal_dates = snapshots.index.get_level_values("day").unique()
    if not signal_dates.isin(weeks).all():
        raise ValueError("Snapshot date outside supplied weekly calendar")
    if not set(price_horizons).issubset({1, 2, 3, 4}) or 1 not in price_horizons:
        raise ValueError("Expected price horizons in weeks 1–4, including week 1")
    asof = market.sessions[-1]
    by_day = dict(tuple(snapshots.groupby(level="day")))
    requests = []
    label_keys = set()
    for i, signal in enumerate(weeks):
        if signal not in by_day:
            continue
        codes = by_day[signal].index.get_level_values("code")
        for h in sorted(set(price_horizons)):
            start = (
                weeks[i + h - 1] if i + h < len(weeks) and weeks[i + h] < asof else None
            )
            requests.append((signal, h, start))
            if start is not None:
                label_keys.update((start, c) for c in codes)
    labels = pd.Series(dtype=float)
    if label_keys:
        index = pd.MultiIndex.from_tuples(sorted(label_keys), names=["day", "code"])
        bounded = bounded_config(cfg, asof)
        labels = development_labels(
            market, bounded, pd.DataFrame(index=index)
        ).label_return
    rows = []
    scores = [
        k
        for k in ("price_score", "model_score", "double_low_score", "premium_score")
        if k in snapshots
    ]
    for day, horizon, start in requests:
        sample = by_day[day].droplevel("day")
        ret = (
            labels.xs(start, level="day")
            if start is not None
            else pd.Series(dtype=float)
        )
        for field in scores if horizon == 1 else ["price_score"]:
            pair = sample[[field]].join(ret.rename("realized")).dropna()
            ic = np.nan
            if len(pair) >= 2 and (pair.nunique() >= 2).all():
                ranked = pair.rank(method="average")
                ic = ranked.iloc[:, 0].corr(ranked.iloc[:, 1])
            rows.append((day, field, horizon, len(sample), len(pair), ic))
    return pd.DataFrame(rows, columns=columns)
