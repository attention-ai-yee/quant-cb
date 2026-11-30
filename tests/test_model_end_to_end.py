"""Exercise the registered M5 entry point exclusively against a fictional DuckDB."""

import json
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from quant_cb.config import load
from quant_cb import corrections
from quant_cb.model_v2 import evaluate_development
from quant_cb.store import Store


def fictional_development_store():
    cal = pd.bdate_range("2018-10-01", "2018-12-31")
    for year in range(2019, 2024):
        cal = cal.append(pd.bdate_range(f"{year}-11-01", f"{year}-12-31"))
    dates = cal.strftime("%Y%m%d")
    first, last = dates[0], dates[-1]
    n = 54
    codes = [f"110{i:03d}.SH" for i in range(200, 200 + n)]
    issuers = [f"600{i:03d}.SH" for i in range(200, 200 + n)]
    db = Store(Path("data/revalidated_dev"))

    def put(api, **columns):
        db.put(
            api,
            pd.DataFrame(columns),
            {"source": "fiction", "start_date": first, "end_date": last},
            "",
            last,
        )

    try:
        put("trade_cal", cal_date=dates, is_open="1")
        put(
            "cb_basic",
            ts_code=codes,
            stk_code=issuers,
            bond_short_name=codes,
            bond_full_name="合成公开发行可转债",
            cb_type="CB",
            exchange="SH",
            list_date=first,
            delist_date=None,
            value_date=first,
            maturity_date="20281101",
            issue_rating="AA",
            issue_size=5e8,
            rate_clause="",
        )
        put(
            "cb_contract",
            ts_code=codes,
            list_date=first,
            conv_start_date=first,
            conv_end_date="20281101",
            par=100.0,
            call_clause="收盘价不低于当期转股价格的130%",
        )
        put(
            "cb_share",
            ts_code=codes,
            publish_date=first,
            end_date=first,
            remain_size=5e8,
        )
        put(
            "namechange",
            ts_code=issuers,
            name="样例正股",
            start_date=first,
            end_date=None,
            ann_date=first,
        )
        put(
            "index_member_all",
            ts_code=issuers,
            in_date=first,
            out_date=None,
            l3_code=[str(i % 8) for i in range(n)],
            l1_name=[f"测试行业{i % 8}" for i in range(n)],
        )
        j, i = np.indices((len(dates), n))
        d = np.repeat(dates.to_numpy(), n)
        c = np.tile(codes, len(dates))
        s = np.tile(issuers, len(dates))
        close = (102 + 3 * np.sin(j / 6 + i / 8) + i / 15).ravel()
        parity = (90 + 2 * np.cos(i + j / 4)).ravel()
        put(
            "cb_daily",
            ts_code=c,
            trade_date=d,
            open=close + 0.05,
            close=close,
            low=close - 0.2,
            high=close + 0.3,
            pre_close=close,
            vol=9000.0,
            amount=9000 * 10 * close / 1e4,
            cb_value=parity,
            cb_over_rate=(close / parity - 1) * 100,
            bond_over_rate=(close / 95 - 1) * 100,
        )
        put(
            "daily",
            ts_code=s,
            trade_date=d,
            close=(9 + np.sin(j / 30 + i / 5)).ravel(),
            vol=10000.0,
        )
        put("adj_factor", ts_code=s, trade_date=d, adj_factor=1.0)
        put(
            "index_daily",
            ts_code=np.repeat(["000832.CSI", "000985.CSI"], len(dates)),
            trade_date=np.tile(dates.to_numpy(), 2),
            close=1000.0,
        )
        return db.snapshot(last)
    finally:
        db.db.close()


def test_physical_slice_rolling_lightgbm_ridge_then_reject_registered_run(
    tmp_path, monkeypatch
):
    config = Path(__file__).resolve().parents[1] / "config" / "strategy_v1.yaml"
    code_repo = subprocess.check_output(
        ["git", "-C", str(config.parents[1]), "rev-parse", "--absolute-git-dir"],
        text=True,
    ).strip()
    monkeypatch.setenv("GIT_DIR", code_repo)
    monkeypatch.chdir(tmp_path)
    Path("config").mkdir()
    shutil.copy(config, "config/strategy_v1.yaml")
    Path("config/coupon_revisions.csv").write_text(
        "ts_code,ann_date,original_pay_date,record_date,pay_date,gross,source,second_source\n",
        encoding="utf8",
    )
    Path("config/verified_corrections.csv").write_text(
        "table,ts_code,date,field,provider_value,verified_value,source,second_source,second_value,second_decimals\n",
        encoding="utf8",
    )
    monkeypatch.setattr(
        corrections, "quote_corrections", corrections.quote_corrections.__wrapped__
    )
    cfg = load()
    snapshot = fictional_development_store()
    reference = Path("development-fictional.json")
    reference.write_text(
        json.dumps(
            {
                "selected": "A",
                "passed": True,
                "config_hash": cfg.digest(),
                "data_hash": snapshot,
            }
        ),
        encoding="utf8",
    )
    out = Path("runs/m5-development")
    result = evaluate_development(reference, out)
    assert result["data_hash"] == snapshot and result["compared_with"] == reference.name
    assert [row["year"] for row in result["folds"]] == [2021, 2022, 2023]
    assert all(row["train"] > 400 and row["predict"] > 0 for row in result["folds"])
    predictions = pd.read_csv(out / "predictions.csv")
    assert predictions[["LightGBM", "Ridge"]].nunique().min() > 1
    assert set(result["metrics"]) == {"LightGBM", "Ridge", "v1"}
    assert len(result["gates"]) == 5 and "三个组合" in (out / "report.md").read_text(
        encoding="utf8"
    )
    assert (out / "lightgbm.txt").exists() == result["admitted"]
    before = (out / "summary.json").read_bytes()
    with pytest.raises(ValueError, match="已登记"):
        evaluate_development(reference, out)
    assert (out / "summary.json").read_bytes() == before
