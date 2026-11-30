from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from quant_cb.config import load
from quant_cb.model_features import _stock_history, features, valuation_residual


def test_t24_recovers_known_residual_and_requires_50_eligible():
    rng = np.random.default_rng(91)
    n = 68
    raw = pd.DataFrame(
        {
            "parity": rng.uniform(60, 120, n),
            "years_left": rng.uniform(1, 5, n),
            "rating_num": rng.integers(1, 6, n),
            "stk_vol_60d": rng.uniform(0.1, 0.5, n),
        }
    )
    settings = dict(load().model_v2["val_dev"], winsorize=[0, 1])
    x = np.column_stack(
        [
            np.log(raw.parity),
            raw[["years_left", "rating_num", "stk_vol_60d"]],
            np.ones(n),
        ]
    )
    noise = rng.normal(0, 0.01, n)
    residual = noise - x @ np.linalg.lstsq(x, noise, rcond=None)[0]
    target = x @ [0.12, 0.03, 0.02, 0.4, -0.6] + residual
    raw["price"] = raw.parity * np.exp(target)
    np.testing.assert_allclose(
        valuation_residual(raw, raw.index, settings), residual, atol=1e-6
    )
    assert valuation_residual(raw, raw.index[:49], settings).isna().all()


class StockStore:
    def __init__(self, calendar, issuers):
        i = np.arange(len(calendar))[:, None]
        j = np.arange(len(issuers))[None, :]
        adjusted = 20 * np.exp(0.0002 * i + 0.004 * np.sin(i / 3 + j) + i * j / 200000)
        factors = np.broadcast_to(np.where(i < 35, 1.0, 2.0), adjusted.shape)
        self.frames = {}
        for table, name, values in [
            ("daily", "close", adjusted / factors),
            ("adj_factor", "adj_factor", factors),
        ]:
            wide = pd.DataFrame(
                values, index=calendar.strftime("%Y%m%d"), columns=issuers
            )
            self.frames[table] = (
                wide.rename_axis(index="trade_date", columns="ts_code")
                .stack()
                .rename(name)
                .reset_index()
            )
        self.adjusted = adjusted
        self.calls = []

    def tables(self):
        return set(self.frames)

    def read(self, api, until, since):
        self.calls.append((api, since, until))
        rows = self.frames[api]
        return rows[rows.trade_date.between(since, until)].copy()


def synthetic_inputs():
    cfg = load()
    cal = pd.bdate_range("2020-03-01", periods=64)
    code = pd.Index([f"110{i:03d}.SH" for i in range(1, 55)], name="code")
    issuers = [f"600{i:03d}.SH" for i in range(len(code))]
    i = np.arange(len(code))
    day = pd.DataFrame(
        {
            "issuer": issuers,
            "exchange": "SH",
            "public_issue": True,
            "cb_type": "CB",
            "listed_days": 80,
            "vol": 3,
            "stock_vol": 5,
            "suspended_stock": False,
            "close": 99 + i * 0.3,
            "remain_yi": 8.0 + i / 20,
            "avg_amount": 1000.0,
            "stock_name": "合成正股",
            "stock_price": 20.0,
            "rating": np.where(i % 2, "AA", "AA+"),
            "years_left": 2.0 + (i % 5) / 5,
            "call_coverage": True,
            "f11_new_only": False,
            "call_status": None,
            "premium": i * 0.1,
            "stop_notice": False,
            "delist_today": False,
            "bond_over_rate": i * 0.2,
            "cb_value": 80.0 + 4 * np.sin(i / 7),
        },
        index=code,
    )
    day.loc[code[-2:], "f11_new_only"] = True
    day.loc[code[-1], "vol"] = 0
    day.loc[code[0], "bond_over_rate"] = np.nan
    panel = {d: day.copy() for d in cal[-2:]}
    market = SimpleNamespace(sessions=cal, slice=panel.__getitem__)
    return cfg, cal, code, panel, market, StockStore(cal, issuers)


def test_t24_no_future_even_when_later_signal_is_in_same_batch():
    cfg, cal, codes, panel, market, store = synthetic_inputs()
    earlier, later = cal[-2:]
    original, missing, retention = features(store, market, cfg, [earlier, later])
    for rows in store.frames.values():
        rows.loc[rows.trade_date.eq(later.strftime("%Y%m%d")), rows.columns[-1]] = (
            np.nan
        )
    panel[later].loc[:, ["close", "premium", "cb_value"]] = np.nan
    changed, changed_missing, changed_retention = features(
        store, market, cfg, [earlier, later]
    )
    pd.testing.assert_frame_equal(original.loc[earlier], changed.loc[earlier])
    pd.testing.assert_frame_equal(
        retention.loc[earlier], changed_retention.loc[earlier]
    )
    pd.testing.assert_frame_equal(
        missing[missing.day.eq(earlier)],
        changed_missing[changed_missing.day.eq(earlier)],
    )
    assert list(original.columns) == [
        v for group in cfg.model_v2["features"].values() for v in group
    ]
    assert original.loc[earlier].index.tolist() == list(codes[:-2])
    assert list(retention.loc[earlier].index) == [codes[-2]]
    assert original.loc[earlier, "val_dev"].nunique() > 1
    assert original.loc[(earlier, codes[0]), "bond_premium"] == 0.5
    assert retention.loc[(earlier, codes[-2]), "price"] == 1
    assert (
        missing.query(
            "day == @earlier and feature == 'bond_premium'"
        ).missing_count.item()
        == 1
    )
    # Remove one more than the 50-bond threshold. F11 rows cannot supply training observations.
    panel[earlier].loc[codes[:3], "f11_new_only"] = True
    small, shortage, held = features(store, market, cfg, [earlier])
    assert len(small) == 49
    assert small.val_dev.eq(0.5).all() and held.val_dev.eq(0.5).all()
    assert shortage.loc[shortage.feature.eq("val_dev"), "over_threshold"].item()
    assert all(call[2] <= later.strftime("%Y%m%d") for call in store.calls)


def test_stock_lags_use_point_in_time_factors_and_full_calendar():
    _, cal, _, _, _, store = synthetic_inputs()
    h = _stock_history(store, cal)
    a = pd.Series(store.adjusted[:, 0], index=cal)
    assert h["stk_ret_60d"].iloc[-1, 0] == pytest.approx(a.iloc[-1] / a.iloc[-61] - 1)
    assert h["stk_ret_20d"].iloc[-1, 0] == pytest.approx(a.iloc[-1] / a.iloc[-21] - 1)
    assert h["stk_vol_60d"].iloc[-1, 0] == pytest.approx(
        a.pct_change().tail(60).std() * np.sqrt(252)
    )
    factor = store.frames["adj_factor"]
    store.frames["adj_factor"] = factor[
        ~factor.trade_date.eq(cal[-10].strftime("%Y%m%d"))
    ]
    assert np.isnan(_stock_history(store, cal)["stk_vol_60d"].iloc[-1, 0])


def test_held_only_outlier_cannot_move_eligible_fit_or_feature_percentiles():
    cfg, cal, codes, panel, market, store = synthetic_inputs()
    d = cal[-2]
    eligible, missing, retained = features(store, market, cfg, [d])
    extra = codes[-2]
    panel[d].loc[extra, ["cb_value", "bond_over_rate", "avg_amount"]] = [1e5, 1e8, 1e9]
    after, counts, changed = features(store, market, cfg, [d])
    pd.testing.assert_frame_equal(eligible, after)
    pd.testing.assert_frame_equal(missing, counts)
    assert changed.loc[(d, extra), "turnover_20d"] == 1
    assert retained.loc[(d, extra), "turnover_20d"] < 1
