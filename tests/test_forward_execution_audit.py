import json
from datetime import date
import numpy as np
import pandas as pd
import pytest

from forward_cb.reconciliation import (
    benchmark_points,
    reconcile_opening,
    valid_holdings,
)
from forward_cb.runner import exit_layout
from quant_cb.config import load
from scripts.forward_rules import account_config


D = date(2026, 12, 7)
PREV = "2026-12-04"
CODE = "113001.SH"


def write_index(tmp_path, day, close, prev):
    p = tmp_path / "forward-inputs" / day
    p.mkdir(parents=True, exist_ok=True)
    (p / "manifest.json").write_text(json.dumps({"previous": prev}))
    pd.DataFrame(
        [
            dict(
                ts_code="000832.CSI",
                trade_date=day.replace("-", ""),
                pre_close=438.1432,
                close=close,
            )
        ]
    ).to_parquet(p / "index_daily.parquet")


def test_anchor_uses_previous_actual_not_provider_preclose(tmp_path):
    index = "000832.CSI"
    write_index(tmp_path, PREV, 430.5289, "2026-12-03")
    write_index(tmp_path, str(D), 429.0515, PREV)
    with pytest.raises(FileNotFoundError):
        benchmark_points(tmp_path, PREV, str(D), index)
    write_index(tmp_path, "2026-12-03", 438.1433, "")
    change, gap, _ = benchmark_points(tmp_path, PREV, PREV, index)
    assert gap == pytest.approx(-0.0001) and change == 430.5289 / 438.1433
    assert benchmark_points(tmp_path, PREV, str(D), index)[0] == 429.0515 / 438.1433
    write_index(tmp_path, str(D), np.nan, PREV)
    with pytest.raises(ValueError, match="指数点位"):
        benchmark_points(tmp_path, PREV, str(D), index)


def audit(
    *,
    lots=1,
    goal=1,
    unit="lots",
    side="buy",
    kind="C1",
    cash=20000,
    volume=100,
    events=(),
    duplicate=False,
    carried=False,
    missed=False,
    reason="rebalance",
):
    order = dict(code=CODE, signal=PREV, target=goal, unit=unit, rank=1, reason=reason)
    trade = dict(
        day=str(D), code=CODE, lots=lots, signal=PREV, side=side, reason=reason
    )
    orders = pd.DataFrame([order])
    pending = orders if carried else orders.iloc[:0]
    fills = pd.DataFrame([trade] * (2 if duplicate else 1))
    if lots is None:
        fills = fills.iloc[:0]
    rows = pd.DataFrame(
        [
            dict(
                close=100,
                open=100,
                after_delist=False,
                vol=volume,
                listed_days=10,
                pre_close=100,
                industry="A",
                issuer="X",
                f11_new_only=False,
                stop_notice=False,
                call_status="",
                years_left=4,
                stock_name="A",
                stock_price=10,
                rating="AA",
            )
        ],
        index=[CODE],
    )
    ev = pd.DataFrame([(CODE, e) for e in events], columns=["code", "reason"])
    old = pd.DataFrame(columns=["code", "lots", "mark"]).set_index("code")
    return reconcile_opening(
        kind + "-20k",
        load(),
        20000,
        kind,
        cash,
        old,
        orders,
        fills,
        pending,
        ev,
        rows,
        rows,
        pd.Timestamp(D),
        dict(missed_open=missed, week_end=False, month_end=False),
        set(),
    )


@pytest.mark.parametrize(
    "bad",
    [
        dict(lots=None),
        dict(lots=3),
        dict(lots=0.5),
        dict(lots=1, goal=2),
        dict(lots=3, goal=3),
        dict(side="sell"),
        dict(duplicate=True),
        dict(carried=True),
        dict(missed=True),
        dict(unit="weight"),
        dict(lots=None, volume=0),
        dict(lots=None, cash=999),
        dict(lots=None, events=["cash_shortfall"]),
        dict(lots=1, reason="E2"),
    ],
)
def test_unexplained_execution_rejected(bad):
    assert audit(**bad)[0]


def test_carry_cash_and_delayed_release():
    assert audit() == ([], {CODE: "bought"})
    assert audit(lots=None, cash=999, events=["cash_shortfall"]) == (
        [],
        {CODE: "cash_shortfall"},
    )
    assert audit(lots=None, volume=0, carried=True) == ([], {CODE: "blocked/carry"})
    assert audit(
        lots=None, missed=True, carried=True, events=["signal_unavailable_at_open"]
    ) == ([], {CODE: "signal_unavailable_at_open/carry"})


def test_b2_reprices_and_scales_without_minimum():
    expected = 500 / (1000 * 1.001 * 1.0002)
    assert audit(kind="B2", unit="weight", cash=500, lots=expected)[0] == []
    assert audit(kind="B2", unit="weight", cash=500, lots=0.5)[0]
    assert audit(kind="B2", unit="weight", cash=500, lots=expected, goal=0.8)[0]


def test_industry_issuer_and_lots():
    cfg = account_config(load(), "C1", 20000)
    table = pd.DataFrame(
        dict(industry=["a"] * 4, issuer=["b", "c", "d", "e"]), index=list("abcd")
    )
    h = pd.DataFrame(dict(lots=1, code=list("abcd")))
    assert valid_holdings(h.iloc[:3], table, cfg)
    assert not valid_holdings(h, table, cfg)
    assert not valid_holdings(h.iloc[:1].assign(lots=3), table, cfg)
    assert not valid_holdings(h.iloc[:2], table.assign(issuer="x"), cfg)


def test_legacy_exit_format_does_not_copy_prices_or_change_buys(tmp_path):
    file = tmp_path / "trades.csv"
    trades = pd.DataFrame(
        dict(
            account="C1-20k",
            code=["A", "B"],
            reason="E1",
            side="sell",
            price=[101, 102],
        )
    )
    trades.iloc[::-1].assign(price=1).to_csv(file, index=False)
    display, changes = exit_layout(trades, file)
    assert (
        display.code.tolist() == ["B", "A"]
        and display.price.tolist() == [102, 101]
        and len(changes) == 1
    )
    assert exit_layout(trades.assign(side="buy"), file)[1] == []
    assert exit_layout(trades.assign(reason="rebalance"), file)[1] == []


def test_fixed_ranking_cache_is_disposable_and_order_sensitive(tmp_path):
    from forward_engine import fixed_rankings

    codes = ["113000.SH", "123004.SZ", "118001.SH"]
    fresh = fixed_rankings(codes, tmp_path)
    (only,) = tmp_path.glob("*.ranks")
    assert np.array_equal(fresh, fixed_rankings(codes, tmp_path))
    only.write_bytes(b"broken")
    assert np.array_equal(fresh, fixed_rankings(codes, tmp_path))
    assert not np.array_equal(fresh, fixed_rankings(codes[::-1], tmp_path))
    assert len(list(tmp_path.glob("*.ranks"))) == 2
