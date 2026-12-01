"""One signed v2 cross-sectional evaluation; no portfolio simulation."""

import hashlib
import json
import platform
import re
import sqlite3
import subprocess
from contextlib import closing
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path

import lightgbm as lgb
import numpy as np
import pandas as pd

from quant_cb.config import load
from quant_cb.model_features import features
from quant_cb.model_samples import development_labels
from quant_cb.model_v2 import fit_lightgbm, ic_summary, model_digest, weekly_ic
from quant_cb.pit import build, signal_days
from quant_cb.store import Store

OUT = Path("runs/v2-ic")
SIGNED = "ede15b7ba72729121d9ebdfa2fcabd19e6087b50"
REG = Path("docs/prereg-v2-ic.md")
MODEL_SPEC = "51249b88507619f6e033c1885ad67f703f04578b34c951926e66c01ee88ce7a8"
DEV = "01e4734d6412c519742173bfcf5fc3bf2c07d1cb3cde06c7fc1cbc78baf1ac4e"
TEST = "43c2a1ab019241c50ddff386f915b306964ca58b0ff2a369c90b6d77fa38da85"


def git(*args):
    return subprocess.check_output(["git", *args])


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save_json(filename, obj):
    path = OUT / filename
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf8",
    )
    tmp.replace(path)


def save_table(filename, frame, *, index=False):
    path = OUT / filename
    tmp = path.with_suffix(".csv.tmp")
    frame.to_csv(tmp, index=index, lineterminator="\n", float_format="%.17g")
    tmp.replace(path)


def session_grid(market, start, cfg):
    sessions = market.sessions[market.sessions >= pd.Timestamp(start)]
    return pd.DatetimeIndex(
        sorted(signal_days(sessions, cfg.strategy.rebalance_freq)), name="day"
    )


def fit_once(cfg):
    model = OUT / "model.txt"
    meta_path = OUT / "training.json"
    if meta_path.exists():
        info = json.loads(meta_path.read_text(encoding="utf8"))
        if not model.exists():
            raise RuntimeError(
                "An attempt to fit was recorded without a saved model; automatic refitting is blocked"
            )
        if info.get("model_sha256", digest(model)) != digest(model):
            raise ValueError("Saved model digest changed")
        info["model_sha256"] = digest(model)
        save_json("training.json", info)
        return info
    if model.exists():
        raise ValueError("Model exists without a training receipt")
    period = cfg.backtest
    store = Store(Path("data/revalidated_dev"), read_only=True)
    try:
        latest = store.db.execute("select max(trade_date) from cb_daily").fetchone()[0]
        if latest != period.dev_end.strftime("%Y%m%d"):
            raise ValueError("Unexpected development slice cutoff")
        market = build(store, cfg, period.dev_end)
        if market.snapshot != DEV:
            raise ValueError("Unexpected development snapshot")
        dates = session_grid(market, period.dev_start, cfg)
        x, missing, _ = features(store, market, cfg, dates)
        labels = development_labels(market, cfg, x)
    finally:
        store.db.close()
    if not x.index.is_unique or not x.index.equals(labels.index):
        raise ValueError("Misaligned training sample")
    cutoff = pd.Timestamp(period.dev_end)
    signal = x.index.get_level_values("day")
    mask = (
        (signal >= pd.Timestamp(period.dev_start))
        & (signal <= cutoff)
        & labels.label.notna()
        & labels.label_end.le(cutoff)
    )
    train = x.loc[mask]
    y = labels.loc[mask]
    info = {
        "signed_commit": SIGNED,
        "evaluation_code_sha256": digest(Path(__file__)),
        "model_config_sha256": MODEL_SPEC,
        "development_snapshot": DEV,
        "input_features": list(train.columns),
        "all_eligible_rows": len(x),
        "train_rows": len(train),
        "excluded_rows": len(x) - len(train),
        "first_training_signal": str(train.index.get_level_values("day").min().date()),
        "last_training_signal": str(train.index.get_level_values("day").max().date()),
        "last_label_end": str(y.label_end.max().date()),
        "training_signal_weeks": train.index.get_level_values("day").nunique(),
        "fit_started_utc": datetime.now(UTC).isoformat(),
        "versions": {
            "python": platform.python_version(),
            **{
                name: version(name)
                for name in ["lightgbm", "pandas", "numpy", "duckdb"]
            },
        },
    }
    save_table("training_missing.csv", missing)
    save_json("training.json", info)
    booster = fit_lightgbm(train, y.label, cfg.model_v2)
    tmp = model.with_suffix(".txt.tmp")
    booster.save_model(str(tmp))
    tmp.replace(model)
    info["model_sha256"] = digest(model)
    save_json("training.json", info)
    return info


def summarize_groups(groups):
    return (
        groups.groupby("quintile", sort=True)
        .agg(
            weeks=("day", "size"),
            weeks_with_predictions=("predicted", lambda s: int(s.gt(0).sum())),
            weeks_with_returns=("mean_return", "count"),
            predicted=("predicted", "sum"),
            measured=("measured", "sum"),
            missing_returns=("missing_returns", "sum"),
            mean_weekly_return=("mean_return", "mean"),
        )
        .reset_index()
    )


def evaluate(cfg, info):
    period = cfg.backtest
    store = Store(Path("data/window_audit"), read_only=True)
    try:
        market = build(store, cfg, period.holdout_end, holdout=True)
        if market.snapshot != TEST:
            raise ValueError("Unexpected full snapshot")
        dates = session_grid(market, period.holdout_start, cfg)
        # Use the frozen features and outcome routines on the signed prediction dates.
        bounds = period.model_copy(
            update={"dev_start": period.holdout_start, "dev_end": period.holdout_end}
        )
        interval = cfg.model_copy(update={"backtest": bounds})
        pred_file = OUT / "predictions.csv"
        if not pred_file.exists():
            x, missing, _ = features(store, market, interval, dates)
            if list(x.columns) != info["input_features"] or not x.index.is_unique:
                raise ValueError(
                    "Unexpected feature order or duplicate prediction input"
                )
            save_table("feature_missing.csv", missing)
            booster = lgb.Booster(model_file=str(OUT / "model.txt"))
            predicted = pd.Series(
                booster.predict(x, num_threads=1), index=x.index, name="prediction"
            )
            if not np.isfinite(predicted).all() or len(predicted) != len(x):
                raise ValueError("Missing predictions")
            rows = predicted.reset_index().sort_values(["day", "prediction", "code"])
            cross = rows.groupby("day")
            rows["quintile"] = 1 + (5 * cross.cumcount()) // cross.code.transform(
                "size"
            )
            save_table("predictions.csv", rows)
        # Group membership and predictions are immutable before outcome construction.
        frozen = pd.read_csv(
            pred_file,
            parse_dates=["day"],
            index_col=["day", "code"],
            float_precision="round_trip",
        ).sort_index()
        if not frozen.index.is_unique or not np.isfinite(frozen.prediction).all():
            raise ValueError("Invalid saved prediction table")
        evidence = {
            "model_sha256": info["model_sha256"],
            "predictions_sha256": digest(pred_file),
        }
        receipt = OUT / "prediction_receipt.json"
        if (
            receipt.exists()
            and json.loads(receipt.read_text(encoding="utf8")) != evidence
        ):
            raise ValueError("Saved predictions do not match their model and receipt")
        save_json("prediction_receipt.json", evidence)
        labels = development_labels(market, interval, frozen)
    finally:
        store.db.close()
    if not frozen.index.equals(labels.index) or labels.label_end.max() > pd.Timestamp(
        period.holdout_end
    ):
        raise ValueError("Misaligned or late labels")
    rows = frozen.join(labels)
    save_table("samples.csv", rows, index=True)
    ics = weekly_ic(rows.prediction, labels)
    cross = rows.groupby(level="day")
    weekly = cross.agg(
        eligible=("prediction", "size"),
        measured=("label", "count"),
        distinct_labels=("label", "nunique"),
    ).reindex(dates, fill_value=0)
    weekly["comparable"] = weekly.distinct_labels.gt(1)
    weekly["rank_ic"] = ics
    expected = (
        pd.read_csv(OUT / "feature_missing.csv", parse_dates=["day"])
        .groupby("day")
        .eligible_count.first()
    )
    np.testing.assert_array_equal(weekly.eligible, expected.reindex(dates))
    weekly["coverage"] = weekly.measured / weekly.eligible.where(weekly.eligible.gt(0))
    save_table("weekly_ic.csv", weekly, index=True)
    keys = pd.MultiIndex.from_product([dates, range(1, 6)], names=["day", "quintile"])
    groups = (
        rows.reset_index()
        .groupby(["day", "quintile"])
        .agg(
            predicted=("prediction", "size"),
            measured=("label_return", "count"),
            mean_return=("label_return", "mean"),
        )
        .reindex(keys)
    )
    groups[["predicted", "measured"]] = (
        groups[["predicted", "measured"]].fillna(0).astype(int)
    )
    groups["missing_returns"] = groups.predicted - groups.measured
    groups = groups.reset_index()
    save_table("weekly_quintiles.csv", groups)
    periods = [
        ("all", weekly),
        *((str(y), block) for y, block in weekly.groupby(weekly.index.year)),
    ]
    annual, quintiles = [], []
    for year, block in periods:
        result = ic_summary(block.loc[block.comparable, "rank_ic"])
        annual.append(
            {
                "period": year,
                "signal_weeks": len(block),
                "eligible": int(block.eligible.sum()),
                "measured": int(block.measured.sum()),
                "comparable_weeks": result["labelled_weeks"],
                "valid_weeks": result["measured_weeks"],
                "positive_weeks": int(block.rank_ic.gt(0).sum()),
                "mean_rank_ic": result["mean"],
                "positive_share": result["positive_share"],
            }
        )
        quintiles.append(
            summarize_groups(groups.loc[groups.day.isin(block.index)]).assign(
                period=year
            )
        )
    save_table("annual_ic.csv", pd.DataFrame(annual))
    save_table("annual_quintiles.csv", pd.concat(quintiles, ignore_index=True))
    overall = annual[0]
    mean_pass = (
        overall["mean_rank_ic"] is not None
        and overall["mean_rank_ic"] >= cfg.model_v2["adopt_min_rank_ic"]
    )
    share_pass = (
        overall["positive_share"] is not None
        and overall["positive_share"] >= cfg.model_v2["adopt_min_positive_ic_share"]
    )
    save_json(
        "summary.json",
        {
            "signed_commit": SIGNED,
            "development_snapshot": DEV,
            "holdout_snapshot": TEST,
            "model_config_sha256": MODEL_SPEC,
            **evidence,
            "overall": overall,
            "mean_rank_ic_pass": mean_pass,
            "positive_share_pass": share_pass,
            "both_pass": mean_pass and share_pass,
            "completed_utc": datetime.now(UTC).isoformat(),
        },
    )


def main():
    cfg = load()
    signed = git("show", f"{SIGNED}:{REG.as_posix()}")
    if (
        signed.decode().splitlines() != REG.read_text(encoding="utf8").splitlines()
        or not re.search(r"^签字：\s*Ian\s*$", signed.decode(), flags=re.MULTILINE)
        or model_digest(cfg.model_v2) != MODEL_SPEC
    ):
        raise ValueError("Expected signed preregistration and frozen model config")
    subprocess.run(["git", "merge-base", "--is-ancestor", SIGNED, "HEAD"], check=True)
    if git("diff", "--name-only", SIGNED, "--", "src", "config"):
        raise ValueError("Code or config differs from the signed revision")
    OUT.mkdir(parents=True, exist_ok=True)
    # OS-backed process mutex. A crash releases the transaction; saved stages survive.
    lock = Path(git("rev-parse", "--git-common-dir").decode().strip()) / "quant-cb"
    lock.mkdir(exist_ok=True)
    with closing(sqlite3.connect(lock / "v2-ic-mutex.sqlite", timeout=0)) as db:
        db.execute("begin immediate")
        if (OUT / "summary.json").exists():
            raise ValueError("This evaluation has already completed")
        info = fit_once(cfg)
        evaluate(cfg, info)


if __name__ == "__main__":
    main()
