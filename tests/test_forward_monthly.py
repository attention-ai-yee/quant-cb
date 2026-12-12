import json

import pandas as pd

from forward_cb.monthly import first_due, render_month, verdicts


def test_decision_dates_limits_and_candidate_priority():
    dates = ["2027-05-31", "2027-06-30", "2027-11-30", "2027-12-31"]
    assert first_due(dates, "2026-12-04", 6) == dates[1]
    assert first_due(dates, "2026-12-04", 12) == dates[3]
    names = [
        f"{name}-{cap}k" for cap in (20, 40) for name in ("C1", "C1-W", "C2", "C3")
    ]
    metrics = pd.DataFrame(
        {
            "execution_ok": True,
            "stopped": False,
            "excess_b1": 0.03,
            "max_drawdown": 0.15,
            "return_percentile": 70.0,
            "cagr": 0.1,
        },
        index=names,
    )
    ic = pd.DataFrame(
        {"signal": "price_score", "horizon": 1, "rank_ic": [0.03, 0.04, -0.005]}
    )
    assert verdicts(metrics, ic, 6)["selected"] == ["C1-20k"]
    metrics.loc["C1-W-20k", "cagr"] = 0.125
    assert verdicts(metrics, ic, 12)["selected"] == ["C1-W-20k", "C1-40k"]
    metrics.loc["C1-W-20k", "max_drawdown"] = 0.16
    assert verdicts(metrics, ic, 12)["selected"][0] == "C1-20k"
    metrics.loc[[x for x in names if x.startswith("C1")], "stopped"] = True
    metrics.loc["C2-40k", "execution_ok"] = False
    metrics.loc["C2-20k", "return_percentile"] = 1.0
    metrics.loc["C3-40k", "cagr"] = 0.09
    decision = verdicts(metrics, ic, 12)
    assert decision["selected"] == ["C2-20k"]
    assert "C3-40k" not in decision["passed"]
    assert verdicts(metrics, ic, 6)["selected"] == []


def test_monthly_report_reconciles_synthetic_cash_and_detects_missed_exit(tmp_path):
    days = ["2025-01-30", "2025-01-31"]
    code = "113000.SH"
    account = "C1-20k"
    root = tmp_path / "forward-v1/days"
    (tmp_path / "forward-pit").mkdir()
    columns = {
        "trades": "day signal code side lots price amount fee slippage reason account",
        "orders": "day signal code target unit reason rank account",
        "holdings": "day code lots mark value account",
        "cashflows": "day code kind amount date_estimated amount_estimated account",
        "events": "day code reason account",
    }
    for i, day in enumerate(days):
        d = root / day
        d.mkdir(parents=True)
        (d / "meta.json").write_text(
            json.dumps(
                {
                    "first": days[0],
                    "recorded_at": f"{day}T18:05:00+08:00",
                    "feed_asof": day,
                    "week_end": False,
                    "month_end": bool(i),
                    "recovered": False,
                }
            )
        )
        inputs = tmp_path / "forward-inputs" / day
        inputs.mkdir(parents=True)
        pd.DataFrame(
            {"ts_code": ["000832.CSI"], "close": [100.0], "pre_close": [99.9999]}
        ).to_parquet(inputs / "index_daily.parquet")
        if i == 0:
            base = tmp_path / "forward-inputs/2025-01-29"
            base.mkdir()
            pd.read_parquet(inputs / "index_daily.parquet").to_parquet(
                base / "index_daily.parquet"
            )
        (inputs / "manifest.json").write_text(
            json.dumps({"previous": days[0] if i else "2025-01-29"})
        )
        pd.DataFrame(
            {"is_open": 1, "cal_date": ["20250130", "20250131", "20250203"]}
        ).to_parquet(inputs / "announced_calendar.parquet")
        panel = pd.DataFrame(
            {
                "close": 100.0,
                "open": 100.0,
                "vol": 20.0,
                "pre_close": 100.0,
                "after_delist": False,
                "listed_days": 90,
                "call_status": "",
                "years_left": 2.0,
                "stock_name": "公司",
                "stock_price": 12.0,
                "rating": "AA",
                "stop_notice": True,
                "industry": "行业",
                "issuer": "发行人",
                "f11_new_only": False,
            },
            index=pd.MultiIndex.from_tuples(
                [(pd.Timestamp(day), code)], names=["day", "code"]
            ),
        )
        panel.to_parquet(tmp_path / "forward-pit" / (day + ".parquet"))
        nav = 19998.0 if i else 20000.0
        cash = 18998.0 if i else 20000.0
        accounts = [
            [day, account, nav, cash, i, cash / nav],
            [day, "B1-20k", 20000.0, 0, 0, 0],
            [day, "B2-20k", 20000.0, 20000.0, 0, 1],
        ]
        pd.DataFrame(
            accounts, columns=["day", "account", "nav", "cash", "count", "cash_share"]
        ).to_csv(d / "accounts.csv", index=False)
        records = {k: [] for k in columns}
        if i:
            records["trades"] = [
                [
                    day,
                    days[0],
                    code,
                    "buy",
                    1,
                    100.1,
                    1001.0,
                    1.0,
                    1.0,
                    "rebalance",
                    account,
                ]
            ]
            records["holdings"] = [[day, code, 1, 100.0, 1000.0, account]]
            records["orders"] = [[day, day, code, 0, "lots", "E6", 0, account]]
        else:
            records["orders"] = [[day, day, code, 1, "lots", "rebalance", 1, account]]
        for name, cols in columns.items():
            pd.DataFrame(records[name], columns=cols.split()).to_csv(
                d / (name + ".csv"), index=False
            )
    pd.DataFrame(
        {
            "capital": 20000,
            "frequency": "monthly",
            "seed": range(1, 1001),
            "cagr": 0.0,
            "max_drawdown": 0.0,
        }
    ).to_csv(d / "random.csv", index=False)
    pd.DataFrame(columns=["signal", "horizon", "rank_ic"]).to_csv(
        d / "weekly_ic.csv", index=False
    )
    out = tmp_path / "report"
    render_month(tmp_path, *days, out)
    metrics = pd.read_csv(out / "metrics.csv").set_index("account")
    assert (
        metrics.at[account, "execution_ok"] and metrics.at[account, "commission"] == 1.0
    )
    assert (
        metrics.at[account, "slippage"] == 1.0
        and metrics.at[account, "max_drawdown"] > 0
    )
    assert json.loads((out / "decisions.json").read_text()) == []
    checks = pd.read_csv(out / "execution.csv")
    assert checks.loc[checks.account.eq("B1-20k"), "ledger"].all()
    assert (
        checks.loc[checks.account.eq("B1-20k"), "index_pre_close_gap"]
        .abs()
        .gt(0.00009)
        .all()
    )
    index_path = tmp_path / "forward-inputs" / days[1] / "index_daily.parquet"
    prices = pd.read_parquet(index_path)
    prices.assign(close=101.0).to_parquet(index_path)
    render_month(tmp_path, *days, tmp_path / "wrong-index")
    assert not pd.read_csv(tmp_path / "wrong-index/metrics.csv").execution_ok.any()
    prices.to_parquet(index_path)
    pd.DataFrame(columns=columns["orders"].split()).to_csv(
        d / "orders.csv", index=False
    )
    render_month(tmp_path, *days, tmp_path / "damaged")
    assert (
        not pd.read_csv(tmp_path / "damaged/metrics.csv")
        .set_index("account")
        .at[account, "execution_ok"]
    )
