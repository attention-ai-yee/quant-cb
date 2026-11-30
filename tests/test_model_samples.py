import pandas as pd
import pytest

from quant_cb.config import load
from quant_cb.demo import demo_market
from quant_cb.model_samples import development_labels


def feature_rows(*pairs):
    return pd.DataFrame(
        index=pd.MultiIndex.from_tuples(
            [(pd.Timestamp(day), code) for day, code in pairs], names=["day", "code"]
        )
    )


def test_executable_returns_ranks_coupon_and_delayed_exit():
    cfg = load()
    market = demo_market(cfg)
    a, b, c, d = [f"11000{i}.SH" for i in (3, 6, 8, 9)]
    signal, buy, sell, retry = map(
        pd.Timestamp, ("2019-01-11", "2019-01-14", "2019-01-21", "2019-01-22")
    )
    market.panel.loc[(sell, b), "vol"] = 0
    market.panel.loc[(buy, c), "vol"] = 0
    x = feature_rows(*[(signal, code) for code in (a, b, c, d)])
    labels = development_labels(market, cfg, x)
    assert labels.index.equals(x.index)
    assert labels.loc[(signal, a), "label_return"] == pytest.approx(
        (market.panel.at[(sell, a), "open"] + 2 * 0.8)
        / market.panel.at[(buy, a), "open"]
        - 1
    )
    assert labels.loc[(signal, a), "label"] == 1
    assert labels.loc[(signal, b), "label_return"] == pytest.approx(
        market.panel.at[(retry, b), "open"] / market.panel.at[(buy, b), "open"] - 1
    )
    assert labels.loc[(signal, b), "label_reason"] == "delayed_open"
    assert (
        labels.loc[(signal, a), "label_end"]
        == labels.loc[(signal, b), "label_end"]
        == retry
    )
    assert labels.loc[(signal, c), "label_reason"] == "entry_untradable"
    assert pd.isna(labels.loc[(signal, c), "label"])


def test_label_uses_shared_terminal_and_never_reads_beyond_development():
    cfg = load()
    market = demo_market(cfg)
    code = "110001.SH"
    signal, buy, due = map(pd.Timestamp, ("2019-01-18", "2019-01-21", "2019-01-29"))
    market.panel.loc[(pd.Timestamp("2019-01-28"), code), "vol"] = 0
    x = feature_rows((signal, code), ("2019-02-15", "110008.SH"))
    result = development_labels(market, cfg, x)
    row = result.iloc[0]
    assert (
        row.label == 0.5
        and row.label_reason == "redemption_failure"
        and row.label_end == due
    )
    assert row.label_return == pytest.approx(
        101 / market.panel.at[(buy, code), "open"] - 1
    )
    assert (
        pd.isna(result.iloc[-1].label)
        and result.iloc[-1].label_reason == "window_censored"
    )
    cfg.backtest.dev_end = pd.Timestamp("2019-02-14").date()
    with pytest.raises(ValueError, match="开发期入口"):
        development_labels(market, cfg, x)
