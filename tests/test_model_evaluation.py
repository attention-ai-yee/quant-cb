import pandas as pd
import pytest

from quant_cb.config import load
from quant_cb.model_v2 import assess, ic_summary, training_rows, weekly_ic


def test_purge_compares_information_end_to_first_test_signal():
    day = pd.to_datetime(["2020-12-18", "2020-12-25", "2020-12-31", "2021-01-08"])
    index = pd.MultiIndex.from_arrays([day, ["fictional"] * 4], names=["day", "code"])
    samples = pd.DataFrame(
        {
            "label": [1, 0, 1, 0],
            "label_end": pd.to_datetime(
                ["2021-01-07", "2021-01-08", "2021-02-15", "2021-01-18"]
            ),
        },
        index=index,
    )
    assert training_rows(samples, pd.Timestamp("2021-01-08"), 2021).tolist() == [
        True,
        False,
        False,
        False,
    ]


def test_rank_ic_uses_evaluable_labels_and_preregistered_gates():
    days = pd.bdate_range("2019-01-01", periods=80)
    index = pd.MultiIndex.from_product([days[::5], list("ABCD")], names=["day", "code"])
    labels = pd.DataFrame(
        {"label": [1.0, 0.5, 0.0, None] * len(days[::5])}, index=index
    )
    scores = pd.Series([1.0, 0.2, 0.0, -3.0] * len(days[::5]), index=index)
    ic = weekly_ic(scores, labels)
    assert ic.eq(1).all()
    flat_day = scores.copy()
    flat_day.loc[days[0]] = 1
    assert ic_summary(weekly_ic(flat_day, labels))["positive_share"] == pytest.approx(
        (len(ic) - 1) / len(ic)
    )
    nav = pd.DataFrame(
        {
            "v1": 20000.0,
            "Ridge": 20000.0,
            "LightGBM": [20000 + 10 * i + (i % 7) for i in range(len(days))],
        },
        index=days,
    )
    _, gates, _ = assess(
        nav, {"v1": ic * 0, "Ridge": ic * 0, "LightGBM": ic}, 20000, load().model_v2
    )
    assert all(test["pass"] for test in gates.values())
    assert gates["年化超额"]["limit"] == pytest.approx(0.03)
    _, failed, _ = assess(
        nav, {"v1": ic, "Ridge": ic, "LightGBM": -ic}, 20000, load().model_v2
    )
    assert not failed["Rank IC 均值"]["pass"] and not failed["Rank IC 正值占比"]["pass"]
