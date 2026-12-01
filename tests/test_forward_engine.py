import copy
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import forward_engine
from forward_rules import (
    account_config,
    calendar_signals,
    fixed_score,
    plan_orders,
    ranked_pool,
)

from quant_cb.config import load
from quant_cb.demo import demo_market


def sample_pool(n):
    codes = [f"{110000 + i}.SH" for i in range(n)]
    return pd.DataFrame(
        {
            "eligible": True,
            "f11_new_only": False,
            "reasons": "",
            "close": 100.0,
            "premium": np.arange(n),
            "bond_over_rate": 5.0,
            "issuer": codes,
            "industry": codes,
        },
        index=codes,
    )


def test_c1_ties_and_c3_floor():
    pool = sample_pool(11)
    pool.loc[pool.index[4], "bond_over_rate"] = 4
    pool.loc[pool.index[6], "close"] = 99
    assert ranked_pool(pool.sample(frac=1, random_state=7), "C1").index[
        :4
    ].tolist() == list(pool.index[[6, 4, 0, 1]])
    scores = pd.Series(1, index=pool.index)
    c3 = ranked_pool(pool, "C3", scores)
    assert list(c3.index[:2]) == list(pool.index[[6, 4]])
    assert set(pool.index[:3]).isdisjoint(c3.index) and len(c3) == 8


@pytest.mark.parametrize("c,n,k,industry", [(20000, 15, 30, 3), (40000, 30, 60, 6)])
def test_capital_and_c2_quota_and_held_buffer(c, n, k, industry):
    cfg = account_config(load(), "C2", c)
    assert (
        cfg.strategy.n_target,
        cfg.strategy.k_exit,
        cfg.strategy.max_bonds_per_industry,
    ) == (n, k, industry)
    pool = sample_pool(100)
    ranked = ranked_pool(pool, "C2")
    pd.testing.assert_index_equal(
        ranked.index, ranked_pool(pool.iloc[::-1], "C2").index
    )
    keep = ranked[ranked.stratum == 0].index[n // 5]
    out = ranked[ranked.stratum == 0].index[2 * n // 5]
    held = {keep: 1, out: 1}
    _, plan = plan_orders(ranked, "C2", held, c - 2000, cfg, pool.close.to_dict(), {})
    assert keep in plan and out not in plan
    assert (
        ranked.loc[list(plan), "stratum"].value_counts().sort_index().tolist()
        == [n // 5] * 5
    )
    assert fixed_score(20261201, keep) == fixed_score(20261201, keep)


def test_quota_spills_only_to_next_strata():
    pool = sample_pool(100)
    ranked = ranked_pool(pool, "C2")
    ranked.loc[ranked.stratum == 0, "issuer"] = "single"
    _, plan = plan_orders(
        ranked,
        "C2",
        {},
        20000,
        account_config(load(), "C2", 20000),
        pool.close.to_dict(),
        {},
    )
    assert ranked.loc[list(plan), "stratum"].value_counts().sort_index().tolist() == [
        1,
        5,
        3,
        3,
        3,
    ]


def test_exchange_calendar():
    # A holiday Friday, a month boundary on Wednesday and an incomplete week.
    cal = pd.to_datetime(
        ["2026-12-24", "2026-12-28", "2026-12-30", "2027-01-04", "2027-01-05"]
    )
    s = calendar_signals(cal, cal[0], cal[-2])
    assert s["weekly"] == {cal[0], cal[2]} and s["monthly"] == {cal[2]}


def test_prefix_invariance_r_paths_and_events():
    cfg = load()
    m = demo_market(cfg)
    m.panel["bond_over_rate"] = 0.0
    start, end = pd.Timestamp("2019-01-04"), pd.Timestamp("2019-01-23")
    # Different future quotes must not alter any daily prefix ledger.
    altered = copy.deepcopy(m)
    mask = altered.panel.index.get_level_values("day") > end
    altered.panel.loc[mask, ["open", "close", "premium"]] = 400.0

    def run(market, ledger_since=None):
        return forward_engine.run_all(
            market,
            cfg,
            start,
            end,
            m.sessions,
            include_c3=False,
            random_workers=2,
            ledger_since=ledger_since,
        )

    first = run(m)
    other = run(altered)
    r = first["random"]
    assert len(r) == 4000
    for _, g in r.groupby(["capital", "frequency"]):
        assert g.seed.tolist() == list(range(1, 1001))
    pd.testing.assert_frame_equal(r, other["random"])
    for key, account in first["accounts"].items():
        for attr in ("nav", "orders", "trades", "cashflows"):
            pd.testing.assert_frame_equal(
                getattr(account, attr), getattr(other["accounts"][key], attr)
            )
        if not account.trades.empty:
            assert (account.trades.day > account.trades.signal).all()
    account = first["accounts"]["C1-20k"]
    exit_trades = account.trades.query("side=='sell' and reason=='E5'")
    assert (exit_trades.day == pd.Timestamp("2019-01-17")).any()
    np.testing.assert_allclose(
        account.nav.nav,
        account.nav.cash
        + account.nav.day.map(account.holdings.groupby("day").value.sum()).fillna(0),
    )
    since = m.sessions[m.sessions.get_loc(end) - 1]
    recent = run(m, ledger_since=since)
    pd.testing.assert_frame_equal(r, recent["random"])
    for key, earlier in first["accounts"].items():
        for attr in ("nav", "trades", "events", "orders", "holdings", "cashflows"):
            records = getattr(earlier, attr)
            pd.testing.assert_frame_equal(
                records.loc[records.day >= since].reset_index(drop=True),
                getattr(recent["accounts"][key], attr),
                check_dtype=False,
            )


def test_random_kernels_match_reference_accounts_every_day(monkeypatch):
    """Compare actual cash, NAV and quantities, including closures and coupons."""
    cfg = load()
    market = demo_market(cfg)
    market.panel["bond_over_rate"] = 0.0
    seed = 4
    original = forward_engine.ranked_pool

    def random_rank(pool, kind, scores):
        ranked = original(pool, kind, scores)
        if kind in ("C1", "C1-W"):
            return ranked.loc[sorted(ranked.index, key=lambda c: fixed_score(seed, c))]
        return ranked

    monkeypatch.setattr(forward_engine, "ranked_pool", random_rank)
    original_replay = forward_engine.replay
    paths = {}

    def compare(data, cfg, workers):
        ranking = sorted(
            range(len(data["codes"])),
            key=lambda i: fixed_score(seed, data["codes"][i]),
        )

        def collect(inputs, settings, order):
            result = original_replay(inputs, settings, order)
            if order[0].tolist() == ranking:
                kind = "C1-W" if np.array_equal(inputs.signal, data["weekly"]) else "C1"
                paths[f"{kind}-{settings.capital // 1000}k"] = result
            return result

        monkeypatch.setattr(forward_engine, "replay", collect)
        return original_controls(data, cfg, workers)

    original_controls = forward_engine.controls
    monkeypatch.setattr(forward_engine, "controls", compare)
    start, end = pd.Timestamp("2019-01-04"), pd.Timestamp("2019-02-08")
    actual = forward_engine.run_all(
        market, cfg, start, end, market.sessions, include_c3=False
    )
    assert len(paths) == 4
    for key, measures in paths.items():
        account = actual["accounts"][key]
        for column, vector in zip(["nav", "cash", "count"], measures):
            np.testing.assert_allclose(account.nav[column], vector, rtol=0, atol=1e-8)
    flows = actual["accounts"]["C1-W-40k"].cashflows
    assert {"coupon", "redemption_failure"} <= set(flows.kind)


def test_restricted_cash_tier_uses_actual_quantity():
    from research_random import Inputs, Settings, replay

    # One executable buy, then a locked final session with a cash settlement.
    as_float = lambda v: np.asarray(v, dtype=float)[:, None]
    as_mask = lambda v: np.asarray(v, dtype=bool)[:, None]
    on = as_mask([1, 1, 1])
    off = as_mask([0, 0, 0])
    inputs = Inputs(
        as_float([100, 100, 100]),
        as_float([100, 100, 100]),
        on,
        off,
        on,
        off,
        off,
        as_float([np.nan, np.nan, 101]),
        np.array([True, False, False]),
        on,
        off,
        np.zeros((3, 1), dtype=int),
        np.zeros((3, 1), dtype=int),
        np.empty((0, 4)),
        np.array([0.0002]),
    )
    [(day, _, bonds, adjusted)] = forward_engine.settlement_quantity_checks(
        inputs, [(2, 0, 10)]
    )
    for capital, expected in [(1100, 10), (2200, 20)]:
        settings = Settings(capital, 10, 0.001, 1, 0.2, 1, 2, 1, 1, 2)
        rank = np.asarray([[0]])
        original, _, _ = replay(inputs, settings, rank)
        other, _, _ = replay(adjusted, settings, rank)
        assert other[-1] - original[day] == pytest.approx(expected)
        assert bool(other[-1] - original[day] > bonds + 1e-6) == (expected == 20)
