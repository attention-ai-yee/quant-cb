import json

import numpy as np
import pandas as pd
import pytest

from research_forward import attribution as a
from research_forward.books import ACCOUNTS, Books
from server.alerts import notify_results


def fictional_books(root):
    # A signal-only month end, then a trade and a coupon in the new month.
    days = ["2030-12-31", "2031-01-02", "2031-01-31"]
    codes = ["113001.SH", "113002.SH", "113003.SH", "113004.SH"]
    (root / "forward-pit").mkdir(parents=True)
    for i, day in enumerate(days):
        path = root / "forward-v1/days" / day
        path.mkdir(parents=True)
        inp = root / "forward-inputs" / day
        inp.mkdir(parents=True)

        def put(name, obj, path=path):
            (path / name).write_text(json.dumps(obj), encoding="utf8")

        (inp / "manifest.json").write_text(
            json.dumps({"day": day, "previous": days[i - 1] if i else "2030-12-30"})
        )
        panel = pd.DataFrame(
            {
                "code": codes,
                "day": pd.Timestamp(day),
                "issuer": codes,
                "industry": "sector",
                "name": codes,
            }
        )
        panel.set_index(["day", "code"]).to_parquet(
            root / "forward-pit" / (day + ".parquet")
        )
        put("feature-ranks.json", {c: {"price": 0.5} for c in codes})
        pd.DataFrame({"day": day, "code": codes[::-1], "prediction": [0.1] * 4}).to_csv(
            path / "model_scores.csv", index=False
        )
        accounts = []
        pos = []
        trades = []
        payments = []
        for name in ACCOUNTS:
            capital = a.capital(name)
            index = name.startswith("B1")
            held = bool(i) and not index
            profit = 0
            if held:
                code = codes[1] if name.startswith("C3") else codes[0]
                close = 105 if code == codes[1] else 95
                value = close * 10
                pos.append([day, name, code, value])
                if i == 1:
                    trades.append([day, name, code, "buy", 1001, 1.0, 1.0])
                if i == 2:
                    payments.append([day, name, code, "coupon", 8.0])
                profit = value - 1002 + (8 if i == 2 else 0)
            accounts.append(
                [
                    name,
                    capital + profit,
                    0 if index else capital + profit - (value if held else 0),
                    int(held),
                ]
            )
        for rows, file, cols in [
            (accounts, "accounts", "account nav cash count"),
            (pos, "holdings", "day account code value"),
            (trades, "trades", "day account code side amount fee slippage"),
            (payments, "cashflows", "day account code kind amount"),
        ]:
            pd.DataFrame(rows, columns=cols.split()).to_csv(
                path / (file + ".csv"), index=False
            )
        rng = pd.MultiIndex.from_product(
            [[20000, 40000], ["weekly", "monthly"], range(1, 1001)],
            names=["capital", "frequency", "seed"],
        )
        pd.DataFrame({"nav": rng.get_level_values("capital")}, index=rng).to_csv(
            path / "random.csv"
        )
        put(
            "meta.json",
            {
                "day": day,
                "first": days[0],
                "month_end": i != 1,
                "week_end": True,
                "hashes": {f.name: a.sha(f) for f in path.iterdir()},
            },
        )
    return Books(root)


def test_attribution_exact_month_and_read_only_archive(tmp_path, monkeypatch):
    books = fictional_books(tmp_path / "state")
    assert books.filter("2030-12-31") == ({"113001.SH"}, 4)
    dest = a.create(books, "2031-01", tmp_path / "out")
    assert a.create(books, "2031-01", tmp_path / "out") == dest
    summary = pd.read_csv(dest / "metrics.csv").set_index("account")
    assert summary.at["C1-20k", "net"] == -44 and summary.at["C3-20k", "net"] == 56
    assert summary.at["C1-20k", "coupon"] == 8
    assert summary.at["C1-20k", "min_fee_addition"] == pytest.approx(1 - 1001 * 0.0002)
    diff = pd.read_csv(dest / "comparisons.csv").set_index("candidate")
    assert diff.at["C3-20k", "difference"] == pytest.approx(0.005)
    assert diff.at["C3-20k", "avoided_loss"] == pytest.approx(0.0022)
    assert diff.at["C3-20k", "substitutes"] == pytest.approx(0.0028)
    assert diff.at["C1-W-20k", "cost_difference"] == 0
    assert pd.read_csv(dest / "positions.csv").variance_share.isna().all()
    first = a.create(books, "2030-12", tmp_path / "out")
    assert pd.read_csv(first / "bonds.csv").empty
    monkeypatch.setattr(notify_results, "ATTRIBUTION", tmp_path / "out")
    m = tmp_path / "2031-01"
    m.mkdir()
    (m / "meta.json").write_text(json.dumps({"through": "2031-01-31"}))
    official = summary.rename(columns={"return_rate": "month_return"}).assign(
        total_return=0.0, max_drawdown=0.0
    )
    official.to_csv(m / "metrics.csv")
    receipt = tmp_path / "published.json"
    receipt.write_text(json.dumps({"commit": "1" * 40}))
    (m / "decisions.json").write_text("[]")
    assert len(notify_results.observation_lines(m, "original")) == 5
    assert "收益相差 +0.500 点" in notify_results.monthly(m, receipt, "original")[-4]
    official.loc["C3-20k", "month_return"] += 0.02
    official.to_csv(m / "metrics.csv")
    with pytest.raises(ValueError, match="official"):
        notify_results.observation_lines(m, "original")
    safe = notify_results.monthly(m, receipt, "original")
    assert "需核实" in safe[-1] and not any("收益相差" in r for r in safe)
    assert any("report.md" in r for r in safe)
    (dest / "comparisons.csv").write_text("tamper")
    with pytest.raises(ValueError):
        notify_results.observation_lines(m, "original")
    with pytest.raises(ValueError):
        a.create(books, "2031-01", tmp_path / "out")


def test_price_vs_terminal_and_trading_cost_not_double_counted():
    v = a.decompose(0, 1050, 1001, 0, 1, 1, 8, 0, False)
    assert v["price"] == 50 and v["net"] == 56
    s = a.decompose(995, 0, 0, 0, 0, 0, 0, 1005, True)
    assert s["terminal"] == 10 and s["price"] == 0 and s["net"] == 10


def test_variance_and_drawdown_conserve_with_hedging_names():
    ret = np.tile([0.01, -0.02, 0.01, 0.02, -0.005], 5)
    nav = 1000 * np.cumprod(1 + ret)
    prev = np.r_[1000, nav[:-1]]
    daily = pd.DataFrame(
        {"day": range(25), "daily_return": ret, "nav": nav, "previous": prev}
    )
    bonds = pd.concat(
        [
            pd.DataFrame(
                {
                    "day": range(25),
                    "account": "C1-20k",
                    "name": c,
                    "code": c,
                    "net": ret * prev * factor,
                    "daily_contribution": ret * factor,
                    "contribution": ret * prev * factor / 1000,
                    "weight": 0.2,
                }
            )
            for c, factor in (("a", 1.2), ("b", -0.2))
        ]
    )
    risk = a.risk_table(bonds, daily).set_index("code")
    assert risk.at["a", "variance_share"] == pytest.approx(1.2)
    assert risk.at["b", "variance_share"] == pytest.approx(-0.2)
    assert risk.drawdown_loss.sum() == pytest.approx(0.02)
    with pytest.raises(ValueError):
        a.risk_table(bonds.iloc[1:], daily)


def test_no_unobserved_day_or_unbalanced_cash(tmp_path):
    books = fictional_books(tmp_path)
    with pytest.raises(ValueError):
        Books(tmp_path, "2031-01-03")
    with pytest.raises(ValueError, match="正式账本"):
        a.create(books, "2031-01", tmp_path / "reports")
    path = books.folder(books.days[-1]) / "cashflows.csv"
    pd.read_csv(path).iloc[1:].to_csv(path, index=False)
    with pytest.raises(ValueError, match="损益"):
        a.summarize(books, "2031-01")
    with pytest.raises(ValueError, match="摘要不符"):
        Books(tmp_path)
    meta = path.parent / "meta.json"
    altered = json.loads(meta.read_text())
    del altered["hashes"]
    meta.write_text(json.dumps(altered))
    with pytest.raises(ValueError, match="摘要不符"):
        Books(tmp_path)


def test_first_six_and_twelve_month_reports_with_observations(tmp_path, monkeypatch):
    """Sparse fictional exchange, one settlement session per month. No external publisher."""
    from forward_cb.monthly import render_month

    state = tmp_path / "state"
    observed = tmp_path / "observed"
    monkeypatch.setattr(notify_results, "ATTRIBUTION", observed)
    (state / "forward-pit").mkdir(parents=True)
    days = pd.date_range("2030-12-31", periods=13, freq=pd.offsets.MonthEnd()).strftime(
        "%Y-%m-%d"
    )
    columns = {
        "trades": "day signal code side lots price amount fee slippage reason account",
        "orders": "day signal code target unit reason rank account",
        "holdings": "day code lots mark value account",
        "cashflows": "day code kind amount date_estimated amount_estimated account",
        "events": "day code reason account",
        "model_scores": "day code prediction",
        "weekly_ic": "signal horizon rank_ic",
    }
    previous = "2030-12-30"
    base = state / "forward-inputs" / previous
    base.mkdir(parents=True)
    index = pd.DataFrame(
        [{"ts_code": "000832.CSI", "close": 100.0, "pre_close": 100.0}]
    )
    index.to_parquet(base / "index_daily.parquet")
    controls = pd.MultiIndex.from_product(
        [[20000, 40000], ["weekly", "monthly"], range(1, 1001)],
        names=["capital", "frequency", "seed"],
    )
    for i, day in enumerate(days):
        folder = state / "forward-v1/days" / day
        folder.mkdir(parents=True)
        batch = state / "forward-inputs" / day
        batch.mkdir(parents=True)
        index.assign(close=101 + i, pre_close=100 + i - 0.0001).to_parquet(
            batch / "index_daily.parquet"
        )
        next_day = pd.Timestamp(day) + pd.offsets.MonthEnd()
        pd.DataFrame(
            {
                "is_open": [1, 1],
                "cal_date": [day.replace("-", ""), next_day.strftime("%Y%m%d")],
            }
        ).to_parquet(batch / "announced_calendar.parquet")
        (batch / "manifest.json").write_text(
            json.dumps({"previous": previous, "day": day})
        )
        previous = day
        panel = pd.DataFrame(
            [
                {
                    "day": pd.Timestamp(day),
                    "code": "000000.SH",
                    "name": "虚构",
                    "issuer": "x",
                    "industry": "y",
                }
            ]
        )
        panel.set_index(["day", "code"]).to_parquet(
            state / "forward-pit" / (day + ".parquet")
        )
        for name, cols in columns.items():
            pd.DataFrame(columns=cols.split()).to_csv(
                folder / (name + ".csv"), index=False
            )
        (folder / "feature-ranks.json").write_text("{}")
        pd.DataFrame(
            {
                "nav": controls.get_level_values("capital"),
                "max_drawdown": 0.0,
                "cagr": 0.0,
            },
            index=controls,
        ).to_csv(folder / "random.csv")
        accounts = []
        for name in ACCOUNTS:
            cap = a.capital(name)
            b1 = name.startswith("B1")
            accounts.append(
                [
                    day,
                    name,
                    cap * (101 + i) / 100 if b1 else cap,
                    0 if b1 else cap,
                    0,
                    0 if b1 else 1,
                ]
            )
        pd.DataFrame(
            accounts, columns=["day", "account", "nav", "cash", "count", "cash_share"]
        ).to_csv(folder / "accounts.csv", index=False)
        meta = {
            "day": day,
            "first": days[0],
            "month_end": True,
            "week_end": False,
            "feed_asof": day,
            "recorded_at": day + "T21:00:00+08:00",
            "recovered": False,
            "hashes": {p.name: a.sha(p) for p in folder.iterdir()},
        }
        (folder / "meta.json").write_text(json.dumps(meta))
    for offset in (0, 6, 12):
        stamp = days[offset]
        month = stamp[:7]
        official = tmp_path / "official" / month
        render_month(state, days[0], stamp, official)
        assert pd.read_csv(official / "metrics.csv").execution_ok.all()
        decisions = json.loads((official / "decisions.json").read_text())
        assert [r["months"] for r in decisions] == ([offset] if offset else [])
        assert all(not r["selected"] for r in decisions)
        (official / "meta.json").write_text(json.dumps({"through": stamp}))
        saved = a.create(Books(state, stamp), month, observed)
        deltas = pd.read_csv(saved / "comparisons.csv")
        assert deltas.difference.eq(0.0).all()
        assert len(notify_results.observation_lines(official, "original")) == 5
