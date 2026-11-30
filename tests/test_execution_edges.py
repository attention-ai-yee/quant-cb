import pandas as pd
import pytest

from quant_cb.announcements import coupon_schedule
from quant_cb.config import load
from quant_cb.demo import demo_market
from quant_cb.engine import simulate
from quant_cb.provider import Client
from quant_cb.strategy import universe


def test_locked_buy_and_priority_on_open_gap():
    cfg = load()
    m = demo_market(cfg)
    day = pd.Timestamp("2019-01-07")
    leader = (day, "110001.SH")
    m.panel.at[leader, "open"] = m.panel.at[leader, "pre_close"] * (
        1 + cfg.execution.price_limit_pct
    )
    r = simulate(m, cfg)
    assert r.trades[(r.trades.code == leader[1]) & (r.trades.day == day)].empty
    assert r.trades[(r.trades.code == leader[1]) & (r.trades.side == "buy")].day.iloc[
        0
    ] == pd.Timestamp("2019-01-08")


def test_selling_on_payment_day_keeps_entitlement():
    cfg = load()
    m = demo_market(cfg)
    record = pd.Timestamp("2019-01-14")
    mask = (m.panel.index.get_level_values("day") >= record) & (
        m.panel.index.get_level_values("code") == "110003.SH"
    )
    m.panel.loc[mask, "stock_name"] = "ST样本"
    r = simulate(m, cfg)
    assert (
        len(
            r.trades[
                (r.trades.day == pd.Timestamp("2019-01-15"))
                & (r.trades.code == "110003.SH")
                & (r.trades.side == "sell")
            ]
        )
        == 1
    )
    assert r.cashflows[r.cashflows.kind == "coupon"].amount.to_list() == [32.0]


def test_fractional_benchmark_uses_only_proportional_fees():
    cfg = load()
    cfg.execution.capital_yuan = 23
    result = simulate(demo_market(cfg), cfg, style="B2")
    assert not result.trades.empty
    rate = result.trades.code.str[-2:].map(cfg.execution.commission_rate)
    assert result.trades.fee.to_numpy() == pytest.approx(result.trades.amount * rate)
    assert (result.nav.cash >= -1e-9).all()
    assert cfg.execution.min_commission_yuan == 1


def test_frozen_cash_waits_for_announced_redemption_date():
    cfg = load()
    m = demo_market(cfg)
    old = pd.Timestamp("2019-01-29")
    later = pd.Timestamp("2019-01-31")
    code = "110001.SH"
    old_key = (old, code)
    extra = []
    for d in (old + pd.DateOffset(days=1), later):
        row = m.panel.loc[[old_key]].copy()
        row.index = pd.MultiIndex.from_tuples([(d, code)], names=["day", "code"])
        row["after_delist"] = True
        row["delist_today"] = False
        row["stop_notice"] = True
        row["redemption"] = d == later
        row["redemption_day"] = later.strftime("%Y%m%d")
        extra.append(row)
    m.panel = pd.concat([m.panel, *extra]).sort_index()
    m.panel.at[old_key, "redemption"] = False
    m.panel.at[old_key, "redemption_day"] = later.strftime("%Y%m%d")
    r = simulate(m, cfg)
    paid = r.cashflows[r.cashflows.kind == "redemption_failure"].iloc[0]
    assert (paid.day, paid.amount) == (later, 2020.0)
    assert r.holdings[
        (r.holdings.day == old) & (r.holdings.code == code)
    ].lots.to_list() == [2]


def test_rate_clause_weekend_and_final_payment():
    basic = pd.DataFrame(
        [
            {
                "ts_code": "110001.SH",
                "list_date": "20160101",
                "delist_date": None,
                "maturity_date": "20190707",
                "rate_clause": "20170707-20180706,票面利率:1.00%;20180707-20190706,票面利率:2.00%",
            }
        ]
    )
    df = coupon_schedule(basic, pd.bdate_range("2017-07-01", "2019-07-15"))
    assert df[["record_date", "pay_date", "gross"]].to_records(
        index=False
    ).tolist() == [("20180706", "20180709", 1.0)]
    # A registration before listing confers no entitlement on an exchange buyer.
    basic.loc[0, "list_date"] = "20180709"
    assert coupon_schedule(basic, pd.bdate_range("2017-07-01", "2019-07-15")).empty


def test_pagination_preserves_all_rows_and_parameters(monkeypatch):
    client = object.__new__(Client)
    pages = []

    def request(api, params, fields):
        pages.append(params.copy())
        i = params["offset"]
        return {"fields": ["x"], "items": [[i]], "has_more": i == 0}

    monkeypatch.setattr(client, "request", request)
    assert client.frame("cb_daily", {"trade_date": "20190104"}).x.tolist() == [0, 1]
    assert pages == [
        {"trade_date": "20190104", "offset": 0},
        {"trade_date": "20190104", "offset": 1},
    ]


@pytest.mark.parametrize(
    "field,value,column,replacement,reason",
    [
        ("min_listed_days", 20, "listed_days", 18, "F1"),
        ("price_min", 100, "close", 99, "F3"),
        ("price_max", 110, "close", 111, "F3"),
        ("min_remain_size_yi", 2, "remain_yi", 1.8, "F4"),
        ("min_avg_amount_20d_wan", 900, "avg_amount", 700, "F5"),
        ("min_stock_price", 3, "stock_price", 2.5, "F7"),
        ("min_rating", "AA+", "rating", "AA", "F8"),
        ("min_years_to_maturity", 1, "years_left", 0.8, "F9"),
        ("near_maturity_min_price", 102, "close", 101, "F10"),
    ],
)
def test_filter_thresholds_are_configured(
    field, value, column, replacement, reason, sample
):
    cfg = load()
    row = sample.iloc[[0]].copy()
    row["years_left"] = 0.8 if reason == "F10" else 2.0
    row["close"] = 101.0
    row[column] = replacement
    assert universe(row, cfg).eligible.iloc[0]
    setattr(cfg.universe, field, value)
    assert reason in universe(row, cfg).reasons.iloc[0].split("|")


@pytest.fixture(scope="module")
def sample():
    cfg = load()
    return demo_market(cfg).slice("2019-01-04")
