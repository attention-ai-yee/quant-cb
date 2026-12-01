"""Train the admitted C3 model once; emit engineering-only historical scores."""

import json
import os
import platform
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path

import pandas as pd

from quant_cb.config import load
from quant_cb.model_features import features
from quant_cb.model_samples import development_labels
from quant_cb.model_v2 import fit_lightgbm, model_digest
from quant_cb.pit import build, signal_days
from quant_cb.store import Store

from .models import (
    MODEL_DIR,
    SNAPSHOT,
    SPEC,
    admission,
    bounded_config,
    predict_frame,
    sha256_file,
)


def write_json(path, obj):
    tmp = path.with_suffix(".json.tmp")
    tmp.write_bytes(
        (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf8")
    )
    os.replace(tmp, path)


def train_and_export():
    verdict = admission()
    if not verdict["included"]:
        return
    cfg = load()
    if model_digest(cfg.model_v2) != SPEC:
        raise ValueError("Model config differs from preregistration")
    end = cfg.backtest.holdout_end
    bound = bounded_config(cfg, end)
    store = Store(Path("data/window_audit"), read_only=True)
    try:
        market = build(store, bound, end)
        if market.snapshot != SNAPSHOT:
            raise ValueError("Input snapshot differs from registration")
        days = market.sessions[market.sessions >= pd.Timestamp(cfg.backtest.dev_start)]
        weekly = sorted(signal_days(days, "weekly"))
        monthly = days[~days.to_period("M").duplicated(keep="last")]
        dates = pd.DatetimeIndex(sorted(set(weekly) | set(monthly)))
        x, _, retention = features(store, market, bound, dates)
        MODEL_DIR.mkdir(exist_ok=True, parents=True)
        model_path = MODEL_DIR / "model.txt"
        receipt = MODEL_DIR / "training.json"
        if not receipt.exists():
            if model_path.exists():
                raise ValueError("Frozen model exists without its training receipt")
            train = x.loc[x.index.get_level_values("day").isin(weekly)]
            labels = development_labels(market, bound, train)
            y = labels.loc[
                labels.label.notna() & labels.label_end.le(pd.Timestamp(end))
            ]
            meta = {
                "snapshot_sha256": SNAPSHOT,
                "model_config_sha256": SPEC,
                "admission": verdict,
                "start": str(cfg.backtest.dev_start),
                "end": str(end),
                "features": list(x.columns),
                "eligible_bond_weeks": len(train),
                "training_rows": len(y),
                "training_weeks": y.index.get_level_values("day").nunique(),
                "last_training_signal": str(
                    y.index.get_level_values("day").max().date()
                ),
                "last_label_available": str(y.label_end.max().date()),
                "versions": {
                    "python": platform.python_version(),
                    "lightgbm": version("lightgbm"),
                    "pandas": version("pandas"),
                    "numpy": version("numpy"),
                },
                "started_utc": datetime.now(UTC).isoformat(),
            }
            # Exclusive claim before the fit prevents concurrent or accidental second fits.
            with (MODEL_DIR / "fit-once.json").open("x", encoding="utf8") as claim:
                json.dump(
                    {"snapshot": SNAPSHOT, "started_utc": meta["started_utc"]}, claim
                )
            booster = fit_lightgbm(train.loc[y.index], y.label, cfg.model_v2)
            model_path.write_bytes(booster.model_to_string().encode("utf8"))
            meta["model_sha256"] = sha256_file(model_path)
            write_json(receipt, meta)
        frame = pd.concat([x, retention], verify_integrity=True).sort_index()
        scores = predict_frame(frame, cfg).to_frame()
        scores["retention_only"] = scores.index.isin(retention.index)
        checks = Path("reports/forward-check")
        checks.mkdir(exist_ok=True, parents=True)
        dest = checks / "c3-predictions.csv"
        tmp = dest.with_suffix(".csv.tmp")
        scores.to_csv(tmp, float_format="%.17g", lineterminator="\n")
        os.replace(tmp, dest)
        print(
            f"C3 frozen. {len(scores)} historical scores for {len(dates)} signal closes.",
            flush=True,
        )
    finally:
        store.db.close()


if __name__ == "__main__":
    train_and_export()
