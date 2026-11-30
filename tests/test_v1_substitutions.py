import numpy as np
import pandas as pd
import pytest

from quant_cb.v1_rules import (
    call_window,
    disclosure_days,
    estimated_price,
    ratio_from_clause,
)


def test_contract_threshold_and_cooldown_on_exchange_sessions():
    assert ratio_from_clause("收盘价不低于当期转股价格的125%") == (1.25, False)
    assert ratio_from_clause("收盘价不低于当期转股价格的(含130%)") == (1.3, False)
    assert ratio_from_clause("当期利息计税20%") == (1.3, True)
    flags = np.ones(60, dtype=bool)
    hits = np.zeros(60, dtype=int)
    hits[:15] = 1
    releases = np.zeros(60, dtype=bool)
    state = call_window(flags, flags, hits, releases)
    assert np.flatnonzero(state[:, 2]).tolist() == [14]
    assert np.flatnonzero(state[:, 1]).tolist() == list(range(14, 44))
    releases[20] = True
    assert not call_window(flags, flags, hits, releases)[20:, 1].any()
    active = flags.copy()
    active[:5] = False
    assert not call_window(flags, active, hits, releases)[:, 2].any()
    traded = flags.copy()
    traded[3] = False
    assert not call_window(traded, flags, hits, releases)[:, 2].any()


def test_date_only_and_timed_disclosures_share_signal_cutoff():
    df = pd.DataFrame(
        {
            "ts_code": ["a", "b", "c"],
            "ann_date": "20230106",
            "available_date": "20230106",
            "is_call": "公告不强赎",
        }
    )
    clocks = df.iloc[1:].assign(published_at=["2023-01-06 14:59", "2023-01-06 15:01"])
    assert disclosure_days(df, 1, clocks).available_date.tolist() == [
        "20230107",
        "20230106",
        "20230107",
    ]
    assert disclosure_days(df, 2, clocks).available_date.tolist() == [
        "20230108",
        "20230106",
        "20230107",
    ]


def test_estimate_uses_current_coupon_and_actual_days():
    value = estimated_price(
        "20210101-20211231,票面利率:1.0%;20220101-20221231,票面利率:2.0%",
        100,
        pd.Timestamp("2022-04-11"),
        0.20,
    )
    assert value == pytest.approx(100 + 2 * 100 / 365 * 0.8)


def test_buy_only_block_and_actual_estimated_settlement():
    from quant_cb.config import load
    from quant_cb.demo import demo_market
    from quant_cb.engine import simulate

    cfg = load()
    m = demo_market(cfg)
    original = simulate(m, cfg)
    day = pd.Timestamp("2019-01-11")
    kept = original.holdings.query("day==@day").code
    code = next(
        c
        for c in kept
        if c not in {"110001.SH", "110002.SH", "110003.SH", "110004.SH"}
        and not ((original.trades.code == c) & (original.trades.signal == day)).any()
    )
    m.panel.at[(day, code), "f11_new_only"] = True
    bond = "110001.SH"
    final = (pd.Timestamp("2019-01-29"), bond)
    m.panel.at[final, "redemption_day"] = None
    m.panel.at[final, "redeem_price"] = np.nan
    m.settlement_terms[bond] = ("20181001-20190930,票面利率:2.00%", 100)
    result = simulate(m, cfg)
    assert not ((result.trades.code == code) & (result.trades.signal == day)).any()
    note = result.events[result.events.reason.str.startswith("估算结算")].iloc[0]
    assert note.code == bond and "日期=1 金额=1" in note.reason and "E1" in note.reason
    assert (
        result.cashflows[result.cashflows.kind == "redemption_failure"].amount.iloc[0]
        > 2000
    )
