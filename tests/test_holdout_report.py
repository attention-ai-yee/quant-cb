import io
import json
from types import SimpleNamespace

import pandas as pd
import pytest

from quant_cb.config import load
from quant_cb.engine import Result
from quant_cb.holdout_report import _verdicts, render_holdout_report


def synthetic_accounts():
    cfg = load()
    calendar = pd.bdate_range("2040-12-27", periods=7)
    days = calendar[1:]
    cfg.backtest.holdout_end = days[-1].date()
    cfg.backtest.holdout_start = days[0].date()
    code, other = "110001.SH", "127002.SZ"
    objects = {}
    cp = pd.MultiIndex.from_product([days, [code, other]], names=["day", "code"])
    panel = pd.DataFrame(
        {
            "open": 100.0,
            "redemption": False,
            "terminal": False,
            "delist_today": False,
            "terminal_kind": None,
            "call_status": None,
        },
        index=cp,
    )
    panel.loc[(days[3], code), ["redemption", "call_status"]] = [True, "公告到期赎回"]
    notices = pd.DataFrame(
        [
            [code, days[0], days[1], "到期", days[3], "cb_call", "公告到期赎回"],
            [other, days[0], days[1], "违约", days[3], "terminal", "default"],
        ],
        columns=[
            "code",
            "ann_date",
            "available_date",
            "category",
            "event_date",
            "source",
            "status",
        ],
    )
    market = SimpleNamespace(
        panel=panel,
        sessions=calendar,
        index=pd.DataFrame(
            {cfg.backtest.benchmark_index: [100, 101, 102, 103, 104, 105, 106]},
            index=calendar,
        ),
        notices=notices,
        snapshot="synthetic",
    )
    for label in ("A", "B2", "V-nocredit"):
        capital = cfg.execution.capital_yuan
        # Synthetic SH fill. B2 pays only the proportional commission.
        qty = 10
        fill = 100 * (1 + cfg.execution.slippage)
        amount = qty * fill
        cost = amount * cfg.execution.commission_rate["SH"] if label == "B2" else 1.0
        t = pd.DataFrame(
            [[days[1], days[0], code, "buy", 1.0, fill, amount, cost, "rebalance"]],
            columns=[
                "day",
                "signal",
                "code",
                "side",
                "lots",
                "price",
                "amount",
                "fee",
                "reason",
            ],
        )
        cash = [capital, capital - amount - cost, capital - amount - cost] + [
            capital - amount - cost + 990.0
        ] * 3
        h = pd.DataFrame(
            [[days[1], code, 1.0, 1000.0], [days[2], code, 1.0, 998.0]],
            columns=["day", "code", "lots", "value"],
        )
        asset = [capital, cash[1] + 1000, cash[2] + 998] + cash[3:]
        n = pd.DataFrame(
            {
                "day": days,
                "nav": asset,
                "cash": cash,
                "cash_share": [c / v for c, v in zip(cash, asset)],
            }
        )
        e = pd.DataFrame(
            [[days[1], code, "E2"], [days[3], code, "redemption_failure"]],
            columns=["day", "code", "reason"],
        )
        orders = pd.DataFrame(
            [[days[1], days[1], code, 0, "lots", "E2", 0]],
            columns=["day", "signal", "code", "target", "unit", "reason", "rank"],
        )
        flow = pd.DataFrame(
            [[days[3], code, "redemption_failure", 990.0]],
            columns=["day", "code", "kind", "amount"],
        )
        objects[label] = Result(n, t, e, h, pd.DataFrame(), orders, flow)
    return market, cfg, objects


def test_render_without_strategy_run_and_reconcile_accounts(tmp_path, monkeypatch):
    market, cfg, accounts = synthetic_accounts()
    registry = {"code_commit": "source", "record_commit": "signed"}
    # Shared metrics reads the repo's static data.yaml, never an account or market store.
    monkeypatch.setattr(
        "quant_cb.report.settings", lambda: {"equity_index": "synthetic-equity"}
    )
    monkeypatch.chdir(tmp_path)
    files = render_holdout_report(market, cfg, accounts, registration=registry)
    assert not list(tmp_path.iterdir())
    summary = json.loads(files["summary.json"])
    assert summary["metrics"]["B1"]["cagr"] == pytest.approx(1.06 ** (252 / 6) - 1)
    assert summary["criteria"]["L4"] == {
        "value": None,
        "threshold": 0.50,
        "passed": False,
    }
    assert summary["criteria"]["L5"] == {"value": 1, "threshold": 0.0, "passed": False}
    assert summary["metrics"]["A"]["annual_returns"]["2041"] == pytest.approx(
        accounts["A"].nav.iloc[-1].nav
        / accounts["A"].nav[accounts["A"].nav.day.dt.year.eq(2040)].iloc[-1].nav
        - 1
    )
    assert summary["metrics"]["A"]["slippage_cost"] == pytest.approx(1.0)
    assert summary["metrics"]["B2"]["commission"] == pytest.approx(0.2002)
    assert summary["metrics"]["A"]["total_cost"] == pytest.approx(2.0)
    events = pd.read_csv(io.BytesIO(files["events.csv"]))
    actual = events[events.portfolio.eq("A")]
    assert set(actual[actual.code.eq("110001.SH")].treatment) == {"持有至赎回/到期结算"}
    assert set(actual[actual.code.eq("127002.SZ")].treatment) == {"截至观察日未持仓"}
    assert (
        actual[actual.record_type.eq("结算或摘牌交易日")].iloc[0].prior_close_lots
        == 1.0
    )
    assert not summary["hypotheses"]["H3"]["supported"]


def test_hypotheses_do_not_change_l_and_strict_ties_fail():
    cfg = load()
    a = {
        "cagr": 0.16,
        "max_drawdown": 0.18,
        "top5_profit_share": 0.45,
        "redemption_failures": 0,
        "worst_month": -0.07,
    }
    m = {
        "A": a,
        "B1": {"cagr": 0.08},
        "B2": {"cagr": 0.16},
        "V-nocredit": {**a, "max_drawdown": 0.19},
    }
    limits, hypotheses = _verdicts(m, cfg.holdout_criteria)
    assert all(x["passed"] for x in limits.values())
    assert not hypotheses["H1"]["supported"] and not hypotheses["H3"]["supported"]
    m["B2"]["cagr"] -= 0.01
    m["V-nocredit"]["worst_month"] -= 0.01
    assert all(x["supported"] for x in _verdicts(m, cfg.holdout_criteria)[1].values())
    m["V-nocredit"]["max_drawdown"] = a["max_drawdown"]
    assert not _verdicts(m, cfg.holdout_criteria)[1]["H3"]["supported"]


def test_benchmark_gap_cannot_publish_result():
    market, cfg, accounts = synthetic_accounts()
    market.index = market.index.iloc[1:]
    with pytest.raises(ValueError, match="B1"):
        render_holdout_report(market, cfg, accounts, registration={})


def test_zero_trades_and_simultaneous_default_keep_distinct_treatments():
    market, cfg, accounts = synthetic_accounts()
    code = "110001.SH"
    day = accounts["A"].cashflows.iloc[0].day
    market.panel.loc[(day, code), ["terminal", "terminal_kind"]] = [True, "default"]
    for r in accounts.values():
        r.cashflows.loc[:, "kind"] = "default"
        r.events.loc[r.events.day == day, "reason"] = "default"
        r.cashflows.loc[:, "amount"] = 0.0
        r.nav.loc[r.nav.day.ge(day), ["nav", "cash"]] -= 990.0
    flat = accounts["V-nocredit"]
    for name in ["holdings", "trades", "cashflows", "events", "orders"]:
        setattr(flat, name, pd.DataFrame(columns=getattr(flat, name).columns))
    flat.nav[["nav", "cash"]] = cfg.execution.capital_yuan
    flat.nav["cash_share"] = 1.0
    files = render_holdout_report(
        market,
        cfg,
        accounts,
        registration={"code_commit": "test", "record_commit": "test"},
    )
    summary = json.loads(files["summary.json"])
    assert summary["metrics"]["V-nocredit"]["total_cost"] == 0
    assert summary["criteria"]["L5"]["passed"]
    events = pd.read_csv(io.BytesIO(files["events.csv"]))
    terminal = events[events.record_type.eq("结算或摘牌交易日")].set_index("portfolio")
    assert terminal.loc["A", "category"] == "违约"
    assert terminal.loc["A", "cash_received"] == 0
    assert terminal.loc["A", "treatment"] == "已公告违约，按模型回收率结算"
    assert terminal.loc["V-nocredit", "treatment"] == "截至观察日未持仓"


def test_settlement_diagnostics_and_model_fallback_are_disjoint():
    market, cfg, accounts = synthetic_accounts()
    code = "110001.SH"
    day = accounts["A"].cashflows.iloc[0].day
    market.panel.loc[(day, code), ["redemption", "delist_today", "call_status"]] = [
        False,
        True,
        None,
    ]
    for label, reason in (
        ("B2", "估算结算 日期=1 金额=1 结算前无可执行卖单"),
        ("A", "估算结算 日期=0 金额=1 连续两日无成交"),
    ):
        accounts[label].events.loc[len(accounts[label].events)] = [day, code, reason]
        flows = accounts[label].cashflows
        flows["principal_per_bond"] = 98.0
        flows["interest_per_bond"] = 1.25
        flows["principal_source"] = "合成条款本金"
        flows["interest_source"] = "合成公告利息"
    no_credit = accounts["V-nocredit"]
    no_credit.events.loc[no_credit.events.day.eq(day), "reason"] = "default"
    no_credit.cashflows.loc[:, "kind"] = "default"
    no_credit.cashflows.loc[:, "amount"] = 0.0
    no_credit.nav.loc[no_credit.nav.day.ge(day), ["nav", "cash"]] -= 990.0
    files = render_holdout_report(
        market, cfg, accounts, registration={"code_commit": "x", "record_commit": "x"}
    )
    m = json.loads(files["summary.json"])["metrics"]
    assert m["A"]["settlements"]["estimated_price_only"] == 1
    assert m["B2"]["settlements"]["estimated_both"] == 1
    s = m["V-nocredit"]["settlements"]
    assert (
        s["disclosed_default"],
        s["other_model_recovery"],
        s["estimated_total"],
    ) == (0, 1, 0)
    output = pd.read_csv(io.BytesIO(files["settlements.csv"]))
    details = output[output.record_type.eq("结算明细")].set_index("portfolio")
    assert details.at["B2", "estimated_date"] and details.at["B2", "estimated_price"]
    assert "无成交" in details.at["A", "diagnosis"]
    total = output[output.record_type.eq("组合合计")].set_index("portfolio")
    assert total.at["A", "estimated_net_yuan"] == 990
    assert total.at["V-nocredit", "estimated_net_yuan"] == 0
    assert details.at["A", "principal_source"] == "合成条款本金"


def test_restructuring_paid_later_than_terminal_is_reported_separately():
    market, cfg, accounts = synthetic_accounts()
    code = "110001.SH"
    day = accounts["A"].cashflows.iloc[0].day
    early = market.sessions[market.sessions.get_loc(day) - 1]
    market.notices.loc[
        market.notices.code.eq(code), ["category", "source", "status", "event_date"]
    ] = ["重整清偿", "terminal", "restructuring", early]
    market.panel.loc[(day, code), ["redemption", "call_status"]] = [False, None]
    market.panel.loc[(early, code), ["terminal", "terminal_kind"]] = [
        True,
        "restructuring",
    ]
    market.restructuring = {
        code: pd.DataFrame([{"ann_date": early, "pay_date": day}], index=[early])
    }
    for r in accounts.values():
        r.events.loc[r.events.day.eq(day), "reason"] = "restructuring"
        r.cashflows.loc[:, "kind"] = "restructuring"
    estimated = accounts["B2"]
    estimated.events.loc[len(estimated.events)] = [
        day,
        code,
        "restructuring_net_estimated",
    ]
    estimated.cashflows["principal_per_bond"] = 100.0
    estimated.cashflows["interest_per_bond"] = 0.63
    estimated.cashflows["principal_source"] = "合成债权表本金"
    estimated.cashflows["interest_source"] = "合成清偿公告利息"
    estimated.cashflows.loc[:, "amount"] = 1005.04
    estimated.nav.loc[estimated.nav.day.ge(day), ["cash", "nav"]] += 15.04
    files = render_holdout_report(
        market, cfg, accounts, registration={"code_commit": "x", "record_commit": "x"}
    )
    summary = json.loads(files["summary.json"])
    assert summary["criteria"]["L5"]["value"] == 0
    assert summary["metrics"]["A"]["settlements"]["restructuring"] == 1
    assert summary["metrics"]["A"]["settlements"]["restructuring_verified_yuan"] == 990
    assert summary["metrics"]["A"]["settlements"]["restructuring_estimated_yuan"] == 0
    b2 = summary["metrics"]["B2"]["settlements"]
    assert (b2["estimated_net_count"], b2["restructuring_estimated_yuan"]) == (
        1,
        1005.04,
    )
    assert (b2["restructuring_verified_yuan"], b2["redemption_estimated_count"]) == (
        0,
        0,
    )
    ledger = pd.read_csv(io.BytesIO(files["settlements.csv"]))
    row = ledger[ledger.record_type.eq("结算明细") & ledger.portfolio.eq("B2")].iloc[0]
    assert row.net_per_bond_estimate == 100.504 and row.settled_bonds == 10
    assert row.interest_source == "合成清偿公告利息"
    e = pd.read_csv(io.BytesIO(files["events.csv"]))
    e = e[e.portfolio.eq("A") & e.code.eq(code)]
    assert set(e.category) == {"重整清偿"}
    assert set(e.settlement_day) == {day.date().isoformat()}
    assert set(e.cash_received) == {990.0}
    assert set(e.treatment) == {"按重整方案实际现金清偿"}
