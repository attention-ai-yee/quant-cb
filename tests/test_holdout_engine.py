from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

from quant_cb import demo
from quant_cb.config import load
from quant_cb.engine import SettlementDataError, simulate
from quant_cb.pit import build
from quant_cb.settlement import restructuring, terminal_settlement
from quant_cb.store import Store


def synthetic_config():
    cfg = load()
    cfg.backtest.dev_start = date(2018, 12, 3)
    cfg.backtest.dev_end = date(2018, 12, 31)
    cfg.backtest.holdout_start = date(2019, 1, 2)
    cfg.backtest.holdout_end = date(2019, 2, 15)
    return cfg


def test_holdout_uses_prehistory_but_starts_flat(monkeypatch):
    baseline = load()
    old_market = demo.demo_market(baseline)
    cfg = synthetic_config()
    monkeypatch.setattr(
        demo, "build", lambda store, cfg, end: build(store, cfg, end, holdout=True)
    )
    market = demo.demo_market(cfg)
    assert market.slice("2019-01-02").avg_amount.notna().all()
    for style in ["v1", "B2", "nocredit"]:
        result = simulate(market, cfg, style=style, holdout=True)
        expected = simulate(old_market, baseline, style=style)
        pd.testing.assert_frame_equal(result.nav, expected.nav)
        pd.testing.assert_frame_equal(result.trades, expected.trades)
        day_one = result.nav.iloc[0]
        assert day_one.day.date() == cfg.backtest.holdout_start
        assert day_one.cash == day_one.nav == 20000 and day_one["count"] == 0
        assert result.trades.day.min() > day_one.day
        assert result.orders.signal.min() >= day_one.day
    with pytest.raises(ValueError, match="留出期"):
        simulate(market, cfg, score="B", holdout=True)
    with pytest.raises(ValueError, match="开发期入口"):
        simulate(market, cfg)


def test_late_default_overrides_earlier_payment_schedule(monkeypatch):
    cfg = synthetic_config()
    code = "110001.SH"

    def prepare(store, cfg, end):
        store.db.execute(
            "UPDATE cb_call SET call_date='20190212' WHERE ts_code=?",
            [code],
        )
        store.put(
            "terminal",
            pd.DataFrame(
                [
                    {
                        "ts_code": code,
                        "ann_date": "20190131",
                        "event_date": "20190129",
                        "kind": "default",
                    }
                ]
            ),
            {"source": "fictional late confirmation"},
            "",
            "20190215",
        )
        return build(store, cfg, end, holdout=True)

    monkeypatch.setattr(demo, "build", prepare)
    market = demo.demo_market(cfg)
    report = simulate(market, cfg, holdout=True)
    note = market.notices[market.notices.category.eq("违约")].iloc[0]
    assert note.ann_date == pd.Timestamp("2019-01-31")
    assert note.available_date == pd.Timestamp("2019-02-01")
    flows = report.cashflows[report.cashflows.code.eq(code)].reset_index(drop=True)
    assert list(flows.kind) == ["default"]
    assert flows.iloc[0].day == pd.Timestamp("2019-02-01")
    assert flows.iloc[0].amount == 0
    assert not market.slice("2019-01-31").loc[code, "terminal"]
    assert market.slice("2019-02-01").loc[code, "terminal"]
    held = report.holdings[report.holdings.code.eq(code)]
    assert held.day.max() == pd.Timestamp("2019-01-31")


@pytest.mark.parametrize(
    ("limit", "net", "error"),
    [
        (2012.60, 100.50, None),
        (2012.59, 100.50, "超过全额现金档"),
        (2012.60, None, "缺少个人实收净额"),
    ],
)
def test_restructuring_of_an_ordinary_creditor(monkeypatch, limit, net, error):
    cfg, code = synthetic_config(), "110001.SH"

    def prepare(store, cfg, end):
        terminal = {
            "ts_code": code,
            "ann_date": "20190128",
            "event_date": "20190129",
            "kind": "restructuring",
        }
        plan = {
            "ts_code": code,
            "ann_date": "20190128",
            "pay_date": "20190201",
            "claim_per_bond": 100.63,
            "cash_limit_yuan": limit,
            "cash_per_bond_net": net,
        }
        for api, row in [("terminal", terminal), ("restructuring", plan)]:
            store.put(api, pd.DataFrame([row]), {"source": "fictional"}, "", "20190215")
        return build(store, cfg, end, holdout=True)

    monkeypatch.setattr(demo, "build", prepare)
    market = demo.demo_market(cfg)
    assert market.notices.category.eq("重整清偿").any()
    if error:
        with pytest.raises(SettlementDataError, match=error) as caught:
            simulate(market, cfg, holdout=True)
        assert caught.value.code == code
        assert error in caught.value.reason
        # A bond absent from the account needs no cash valuation.
        ix = market.panel.index.get_level_values("code") == code
        market.panel.loc[ix, "public_issue"] = False
        assert not simulate(market, cfg, holdout=True).holdings.code.eq(code).any()
        return
    result = simulate(market, cfg, holdout=True)
    settlement = result.cashflows[result.cashflows.code.eq(code)]
    assert list(settlement.day) == [pd.Timestamp("2019-02-01")]
    assert list(settlement.kind) == ["restructuring"]
    assert list(settlement.amount) == [20 * net]
    held = result.holdings[result.holdings.code.eq(code)]
    assert held.day.max() == pd.Timestamp("2019-01-31")


def test_registered_recovery_only_on_actual_delisting(monkeypatch):
    cfg, code = synthetic_config(), "110001.SH"

    def prepare(store, cfg, end):
        store.db.execute("delete from cb_call where ts_code=?", [code])
        return build(store, cfg, end, holdout=True)

    monkeypatch.setattr(demo, "build", prepare)
    market = demo.demo_market(cfg)
    result = simulate(market, cfg, style="B2", holdout=True)
    fx = result.cashflows[result.cashflows.code.eq(code)]
    assert list(fx.kind) == ["default"]
    assert list(fx.day) == [pd.Timestamp("2019-01-29")]
    assert list(fx.amount) == [0]


def test_announced_payment_after_evaluation_remains_a_claim(monkeypatch):
    cfg, code = synthetic_config(), "110001.SH"

    def prepare(store, cfg, end):
        store.db.execute(
            "update cb_call set call_date='20190220' where ts_code=?", [code]
        )
        return build(store, cfg, end, holdout=True)

    monkeypatch.setattr(demo, "build", prepare)
    market = demo.demo_market(cfg)
    result = simulate(market, cfg, holdout=True)
    assert not result.cashflows.code.eq(code).any()
    held = result.holdings[result.holdings.code.eq(code)].iloc[-1]
    assert held.day.date() == cfg.backtest.holdout_end
    assert held.stale and held.value > 0


def test_general_estimate_tax_and_priority():
    cfg, code, day = load(), "110998.SH", pd.Timestamp("2019-02-08")
    schedule = pd.DataFrame(
        [
            {
                "pay_date": day,
                "cash_per_bond_net": float("nan"),
                "claim_per_bond": 100.63,
                "cash_limit_yuan": 50315,
                "principal_per_bond": 100.0,
                "interest_per_bond": 0.63,
            }
        ],
        index=[day - pd.Timedelta(days=2)],
    )
    market = SimpleNamespace(
        restructuring={code: schedule},
        redemption_terms={code: schedule},
        settlement_terms={code: (None, 100)},
    )
    for qty in [0.3, 500]:
        estimate = restructuring(market, code, day, qty, 0.20)
        assert estimate.price == pytest.approx(100.504)
        assert 100.63 - estimate.price == pytest.approx(0.126)
        assert estimate.components["interest_per_bond"] == 0.63
    with pytest.raises(SettlementDataError, match="超过全额现金档"):
        restructuring(market, code, day, 500.000001, 0.20)
    row = SimpleNamespace(
        terminal_kind=None,
        redemption=True,
        terminal=False,
        delist_today=False,
        terminal_day=pd.NaT,
        call_status="公告实施强赎",
        redemption_day=day,
        redeem_price=float("nan"),
    )
    paid = terminal_settlement(market, cfg, row, code, day, 1, 99)
    assert paid.price == pytest.approx(100.504)
    assert paid.components["principal_source"]
    row.redeem_price = 100.49
    paid = terminal_settlement(market, cfg, row, code, day, 1, 99)
    assert (paid.price, paid.components) == (100.49, None)
    schedule["cash_per_bond_net"] = 0.0
    observed_zero = restructuring(market, code, day, 1, 0.20)
    assert (observed_zero.price, observed_zero.components) == (0.0, None)


def test_restructuring_estimate_enters_account_and_audit(monkeypatch):
    cfg, code = synthetic_config(), "110001.SH"

    def prepare(store, cfg, end):
        terminal = {
            "ts_code": code,
            "ann_date": "20190128",
            "event_date": "20190129",
            "kind": "restructuring",
        }
        plan = {
            "ts_code": code,
            "ann_date": "20190128",
            "pay_date": "20190129",
            "cash_per_bond_net": None,
            "claim_per_bond": 100.63,
            "cash_limit_yuan": 50315,
            "principal_per_bond": 100,
            "interest_per_bond": 0.63,
        }
        for api, row in [("terminal", terminal), ("restructuring", plan)]:
            store.put(api, pd.DataFrame([row]), {"source": "fictional"}, "", "20190215")
        return build(store, cfg, end, holdout=True)

    monkeypatch.setattr(demo, "build", prepare)
    market = demo.demo_market(cfg)
    result = simulate(market, cfg, holdout=True)
    estimated = result.cashflows[result.cashflows.kind.eq("restructuring")].iloc[0]
    assert estimated.amount == pytest.approx(20 * 100.504)
    assert estimated.principal_per_bond == 100 and estimated.interest_per_bond == 0.63
    assert list(
        result.events[result.events.reason.eq("restructuring_net_estimated")].code
    ) == [code]
    market.panel.loc[
        market.panel.index.get_level_values("code") == code, "public_issue"
    ] = False
    assert (
        not simulate(market, cfg, holdout=True)
        .events.reason.eq("restructuring_net_estimated")
        .any()
    )


def test_estimate_schema_migration_has_same_snapshot_as_new_database(tmp_path):
    old, clean = Store(tmp_path / "old"), Store(tmp_path / "clean")
    try:
        old.db.execute(
            "create table restructuring(ts_code varchar, ann_date varchar, pay_date varchar,"
            "claim_per_bond double, cash_limit_yuan double, cash_per_bond_net double,"
            "available_date varchar, fetched_at varchar)"
        )
        terms = pd.DataFrame(
            [
                {
                    "ts_code": "110001.SH",
                    "ann_date": "20190128",
                    "pay_date": "20190129",
                    "cash_per_bond_net": None,
                    "claim_per_bond": 100.63,
                    "cash_limit_yuan": 50315,
                    "principal_per_bond": 100,
                    "interest_per_bond": 0.63,
                    "cash_per_bond_estimate": 100.504,
                    "estimate_method": "ordinary_interest_tax_20pct",
                }
            ]
        )
        for store in (old, clean):
            store.put("restructuring", terms, {"source": "fictional"}, "", "20190215")
        assert old.snapshot("20190215") == clean.snapshot("20190215")
    finally:
        old.db.close()
        clean.db.close()
