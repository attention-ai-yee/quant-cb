import copy

import numpy as np
import pandas as pd
import pytest

from quant_cb.config import load
from quant_cb.demo import demo_market
from quant_cb.engine import simulate
from quant_cb.report import metrics
from quant_cb.strategy import event_reasons, targets, universe


@pytest.fixture(scope="module")
def fixture():
    cfg = load()
    return cfg, demo_market(cfg)


def test_pit_transitions_and_risk(fixture):
    cfg, m = fixture

    def pool(d):
        return universe(m.slice(d), cfg)

    assert pool("2019-01-15").at["110004.SH", "eligible"]
    assert pool("2019-01-16").at["110004.SH", "reasons"] == "F8"
    assert pool("2019-01-14").at["110002.SH", "reasons"] == "F11"
    assert pool("2019-01-23").at["110002.SH", "eligible"]
    assert "110001.SH" in pool("2019-01-29").index
    assert "110001.SH" not in pool("2019-01-30").index
    frame = m.slice("2019-01-23")
    frame.loc["110002.SH", "call_status"] = "已满足强赎条件"
    assert "F11" in universe(frame, cfg).at["110002.SH", "reasons"]
    frame.loc["110002.SH", "stock_name"] = None
    assert "F6" in universe(frame, cfg).at["110002.SH", "reasons"]


def test_no_future_mutation_changes_decisions(fixture):
    cfg, market = fixture
    altered = copy.deepcopy(market)
    cut = pd.Timestamp("2019-01-18")
    future = altered.panel.index.get_level_values("day") > cut
    altered.panel.loc[future, ["open", "close", "premium"]] = 200
    base = simulate(market, cfg)
    changed = simulate(altered, cfg)
    for attr in ["pools", "orders", "nav", "trades"]:
        expected = getattr(base, attr)
        actual = getattr(changed, attr)
        pd.testing.assert_frame_equal(
            expected[expected.day <= cut], actual[actual.day <= cut]
        )


def test_book_fills_cashflows_and_metrics(fixture):
    cfg, m = fixture
    r = simulate(m, cfg)
    assert (r.trades.day > r.trades.signal).all()
    sold = r.trades.query("code=='110004.SH' and side=='sell'").iloc[0]
    assert (sold.day, sold.reason) == (pd.Timestamp("2019-01-17"), "E5")
    paid = r.cashflows.set_index("kind")
    assert paid.at["coupon", "amount"] == 32  # 20 bonds x 2 yuan x 80%
    assert paid.at["redemption_failure", "amount"] == 2020
    locked = r.holdings[
        (r.holdings.code == "110001.SH")
        & (r.holdings.day == pd.Timestamp("2019-01-25"))
    ]
    assert len(locked) == 1 and locked.stale.all()
    assert (r.nav.cash >= 0).all()
    assert (r.trades.lots % 1 == 0).all()
    assert r.nav["count"].max() <= cfg.strategy.n_target
    np.testing.assert_allclose(
        r.nav.nav,
        r.nav.cash + r.nav.day.map(r.holdings.groupby("day").value.sum()).fillna(0),
    )
    mtr = metrics(r, m, cfg)
    vec = np.r_[cfg.execution.capital_yuan, r.nav.nav]
    assert mtr["max_drawdown"] == pytest.approx(
        1 - np.min(vec / np.maximum.accumulate(vec))
    )
    assert mtr["cagr"] == pytest.approx(
        (vec[-1] / vec[0]) ** (252 / (len(vec) - 1)) - 1
    )
    assert sum(mtr["profit_by_bond"].values()) == pytest.approx(vec[-1] - vec[0])
    np.testing.assert_array_equal(r.nav.nav, simulate(m, cfg).nav.nav)


@pytest.mark.parametrize("block", ["floor", "suspended"])
def test_locked_exit_retries_at_next_open(fixture, block):
    cfg, org = fixture
    m = copy.deepcopy(org)
    key = (pd.Timestamp("2019-01-17"), "110004.SH")
    if block == "floor":
        m.panel.at[key, "open"] = m.panel.at[key, "pre_close"] * (
            1 - cfg.execution.price_limit_pct
        )
    else:
        m.panel.at[key, "vol"] = 0
    r = simulate(m, cfg)
    sale = r.trades.query("code=='110004.SH' and side=='sell'").iloc[0]
    assert sale.day == pd.Timestamp("2019-01-18")
    assert sale.reason == "E5"


def test_default_and_maturity(fixture):
    cfg, org = fixture
    m = copy.deepcopy(org)
    code = "110001.SH"
    idx = m.panel.index.get_level_values("code") == code
    m.panel.loc[idx, "call_status"] = None
    m.panel.loc[idx, "redemption"] = False
    r = simulate(m, cfg)
    assert r.cashflows.query("kind=='default'").iloc[0].amount == 0
    m = copy.deepcopy(org)
    mask = idx & (m.panel.index.get_level_values("day") >= pd.Timestamp("2019-01-24"))
    m.panel.loc[mask, "call_status"] = "公告到期赎回"
    r = simulate(m, cfg)
    assert r.cashflows.query("kind=='redemption_failure'").iloc[0].amount == 2020
    assert "E2" in r.events.reason.to_list()


def test_fractional_and_caps(fixture):
    cfg, m = fixture
    r = simulate(m, cfg, mode="frictionless")
    assert (r.trades.lots % 1 != 0).any() and r.trades.fee.sum() == 0
    pool = universe(m.slice("2019-01-04"), cfg)
    ranked = pool.sort_values("rank_A")
    ranked.loc[ranked.index[:5], "industry"] = "same"
    ranked.loc[ranked.index[5:7], "issuer"] = "same"
    t = targets(ranked, {}, 20000, cfg)
    assert set(ranked.index[:3]) <= t.keys()
    assert not set(ranked.index[3:5]) & t.keys()
    assert ranked.index[5] in t and ranked.index[6] not in t
    existing = {c: 1 for c in ranked.index[:5]}
    assert existing.keys() <= targets(ranked, existing, 15000, cfg).keys()


def test_rules_record_all_reasons_and_config(fixture):
    cfg, m = fixture
    frame = m.slice("2019-01-04").iloc[:1].copy()
    frame.index = ["132001.SH"]
    frame["stock_price"] = 1.0
    frame["stock_name"] = "*ST样本"
    frame["years_left"] = 0.4
    frame["close"] = 88.0
    frame["rating"] = "A"
    frame["vol"] = 0
    frame["listed_days"] = 1
    frame["avg_amount"] = 0
    frame["remain_yi"] = 0.1
    frame["stop_notice"] = True
    frame["call_status"] = "公告实施强赎"
    pool = universe(frame, cfg)
    assert set(pool.reasons.iloc[0].split("|")) == {
        "scope",
        "E6",
        *(f"F{i}" for i in range(1, 12)),
    }
    assert event_reasons(frame.iloc[0], cfg) == "E1|E2|E3|E4|E5|E6"
    cfg = cfg.model_copy(deep=True)
    cfg.universe.price_max = 99.0
    day = m.slice("2019-01-04")
    assert universe(day, cfg).eligible.sum() < universe(day, load()).eligible.sum()
    day["call_coverage"] = False
    assert not universe(day, cfg).eligible.any()
