"""Fixed-score Monte Carlo control (research dependency: numba==0.68.1).

From the repository root: python scripts/research_random.py --workers 4
"""

import argparse
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

import numpy as np
import pandas as pd
from numba import njit
from research_random_inputs import prepare

from quant_cb.config import load


class Inputs(NamedTuple):
    opening: np.ndarray
    close: np.ndarray
    buy: np.ndarray
    sell: np.ndarray
    exists: np.ndarray
    event: np.ndarray
    blocked: np.ndarray
    settle: np.ndarray
    signal: np.ndarray
    eligible: np.ndarray
    keep_only: np.ndarray
    industry: np.ndarray
    issuer: np.ndarray
    coupons: np.ndarray
    rates: np.ndarray


class Settings(NamedTuple):
    capital: float
    lot: int
    slip: float
    min_fee: float
    tax: float
    n_target: int
    k_exit: int
    max_industry: int
    max_issuer: int
    max_lots: int


@njit(cache=True)
def has_room(selected, industries, issuers, c, cfg):
    same_ind = 0
    same_issuer = 0
    for i in selected:
        same_ind += industries[i] == industries[c]
        same_issuer += issuers[i] == issuers[c]
    return same_ind < cfg.max_industry and same_issuer < cfg.max_issuer


@njit(cache=True)
def one_lot_cost(c, marks, rates, cfg):
    gross = cfg.lot * marks[c] * (1 + cfg.slip)
    return gross + max(gross * rates[c], cfg.min_fee)


@njit(cache=True, nogil=True)
def replay(x, cfg, order):
    """Real lots only. Eligibility, execution checks, events and settlements come from v1."""
    ndays, ncodes = x.opening.shape
    positions = np.zeros(ncodes, dtype=np.int32)
    goals = np.full(ncodes, -1, dtype=np.int32)
    urgent = np.zeros(ncodes, dtype=np.bool_)
    marks = np.full(ncodes, np.nan)
    coupon_credit = np.zeros(ndays)
    nav = np.zeros(ndays)
    cash_series = np.zeros(ndays)
    count_series = np.zeros(ndays)
    cash = cfg.capital
    last_signal = 0
    coupon_index = 0
    buy_queue = np.empty(0, dtype=np.int64)
    for d in range(ndays):
        for c in np.flatnonzero(goals >= 0):
            delta = goals[c] - positions[c]
            if delta == 0:
                goals[c] = -1
            elif delta < 0 and x.sell[d, c]:
                gross = -delta * cfg.lot * x.opening[d, c] * (1 - cfg.slip)
                fee = max(gross * x.rates[c], cfg.min_fee)
                if cash + gross >= fee:
                    cash += gross - fee
                    positions[c] += delta
                    goals[c] = -1
                    if positions[c] == 0:
                        urgent[c] = False
        held = list(np.flatnonzero(positions > 0))
        exhausted = False
        for c in buy_queue:
            if goals[c] <= positions[c] or not x.buy[d, c]:
                continue
            if positions[c] == 0 and (
                len(held) >= cfg.n_target
                or not has_room(
                    held, x.industry[last_signal], x.issuer[last_signal], c, cfg
                )
            ):
                continue
            delta = goals[c] - positions[c]
            gross = delta * cfg.lot * x.opening[d, c] * (1 + cfg.slip)
            cost = gross + max(gross * x.rates[c], cfg.min_fee)
            if cost > cash + 1e-8:
                exhausted = True
            if not exhausted:
                if positions[c] == 0:
                    held.append(c)
                positions[c] += delta
                cash -= cost
            goals[c] = -1

        for c in range(ncodes):
            if not np.isnan(x.close[d, c]):
                marks[c] = x.close[d, c]
        while coupon_index < len(x.coupons) and int(x.coupons[coupon_index, 0]) == d:
            record = x.coupons[coupon_index]
            coupon_credit[int(record[2])] += (
                positions[int(record[1])] * cfg.lot * record[3] * (1 - cfg.tax)
            )
            coupon_index += 1
        cash += coupon_credit[d]
        equity = cash
        for c in held:
            if not x.exists[d, c]:
                raise ValueError("Position left the data without a terminal settlement")
            if not np.isnan(x.settle[d, c]):
                if not np.isfinite(x.settle[d, c]):
                    raise ValueError("Held position missing terminal terms")
                credit = positions[c] * cfg.lot * x.settle[d, c]
                cash += credit
                equity += credit
                positions[c] = 0
                goals[c] = -1
                urgent[c] = False
            else:
                equity += positions[c] * cfg.lot * marks[c]
        nav[d] = equity
        cash_series[d] = cash
        count_series[d] = (positions > 0).sum()
        for c in np.flatnonzero((positions > 0) | (goals >= 0)):
            if not x.exists[d, c] or (x.blocked[d, c] and goals[c] > positions[c]):
                goals[c] = -1
            if x.event[d, c]:
                goals[c] = -1
                if positions[c] > 0:
                    urgent[c] = True
        if x.signal[d]:
            # One row of permanent ranks per draw, or date-specific ranks for the parity check.
            ranked = order[0 if len(order) == 1 else d]
            valid = (x.eligible[d] | (x.keep_only[d] & (positions > 0))) & ~urgent
            ranked = ranked[valid[ranked]]
            held = list(np.flatnonzero(positions > 0))
            selected = [c for c in ranked[: cfg.k_exit] if positions[c] > 0]
            plan = np.zeros(ncodes, dtype=np.int32)
            budget = cash
            for c in selected:
                plan[c] = positions[c]
            for c in held:
                if plan[c] == 0:
                    net = positions[c] * cfg.lot * marks[c] * (1 - cfg.slip)
                    budget += net - max(net * x.rates[c], cfg.min_fee)
            for c in ranked:
                if len(selected) >= cfg.n_target:
                    break
                if positions[c] > 0 or x.industry[d, c] < 0 or x.issuer[d, c] < 0:
                    continue
                if not has_room(selected, x.industry[d], x.issuer[d], c, cfg):
                    continue
                cost = one_lot_cost(c, marks, x.rates, cfg)
                if budget >= cost:
                    selected.append(c)
                    budget -= cost
                    plan[c] = 1
            for c in ranked:
                if plan[c] == 0 or x.blocked[d, c]:
                    continue
                cost = one_lot_cost(c, marks, x.rates, cfg)
                while plan[c] < cfg.max_lots and budget >= cost:
                    plan[c] += 1
                    budget -= cost
            goals = np.where(plan != positions, plan, np.int32(-1))
            buy_queue = ranked[goals[ranked] > positions[ranked]]
            last_signal = d
        goals[urgent] = 0
    return nav, cash_series, count_series


def summarize(nav, capital):
    return (
        (nav[-1] / capital) ** (252 / len(nav)) - 1,
        (1 - nav / np.maximum(np.maximum.accumulate(nav), capital)).max(),
    )


def run(period, data, cfg, workers):
    ex, st = cfg.execution, cfg.strategy
    assert ex.cash_rate == 0
    params = Settings(
        ex.capital_yuan,
        ex.lot_bonds,
        ex.slippage,
        ex.min_commission_yuan,
        ex.coupon_tax_rate,
        st.n_target,
        st.k_exit,
        st.max_bonds_per_industry,
        st.max_bonds_per_issuer,
        st.max_lots_per_bond,
    )
    c = data["codes"]
    inputs = Inputs(
        data["open"],
        data["close"],
        data["buy"],
        data["sell"],
        data["exists"],
        data["event"],
        data["blocked"],
        data["settle"],
        data["signal"],
        data["eligible"],
        data["keep_only"],
        data["industry"],
        data["issuer"],
        data["coupons"][data["coupons"][:, 0].argsort(kind="stable")],
        np.array([ex.commission_rate[v.split(".")[-1]] for v in c]),
    )
    archive = (
        Path("runs/holdout-v1/A")
        if period == "holdout"
        else Path("runs/revalidated/20261201-005701-08cdc44af5")
    )
    frozen = pd.read_csv(archive / "nav.csv")
    np.testing.assert_array_equal(
        np.array(frozen.day, dtype="datetime64[D]"), data["days"]
    )
    actual = replay(
        inputs,
        params,
        np.argsort(data["a_score"], axis=1, kind="stable").astype("int64"),
    )
    for name, reconstructed in zip(["nav", "cash", "count"], actual):
        np.testing.assert_allclose(
            reconstructed,
            frozen[name],
            rtol=0,
            atol=1e-7,
            err_msg=f"{period} daily {name} parity",
        )
    print(period, "A daily parity passed", flush=True)

    def one(draw):
        score = [
            hashlib.sha256(f"20261201:{draw}:{code}".encode("ascii")).digest()[:8]
            for code in c
        ]
        order = np.array(
            sorted(range(len(c)), key=score.__getitem__), dtype="int64"
        ).reshape(1, -1)
        try:
            nav, _, _ = replay(inputs, params, order)
        except ValueError as exc:
            raise RuntimeError(f"{period} draw {draw} failed") from exc
        return (period, draw, *summarize(nav, params.capital))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, range(1000)))


def publish(results):
    out = Path("docs/research")
    out.mkdir(exist_ok=True, parents=True)
    rows = pd.DataFrame(results, columns=["period", "draw", "cagr", "max_drawdown"])
    dev = json.loads(
        Path("runs/revalidated/development-f0cd5898caad.json").read_text(
            encoding="utf8"
        )
    )["runs"]
    hold = json.loads(Path("runs/holdout-v1/summary.json").read_text(encoding="utf8"))[
        "metrics"
    ]
    summary = []
    assert set(rows.period) == {"dev", "holdout"}
    for period, group in rows.groupby("period"):
        assert sorted(group.draw) == list(range(1000))
        for metric in ("cagr", "max_drawdown"):
            x = group[metric]
            if not np.isfinite(x).all():
                raise ValueError("Nonfinite path metric")
            observed = dev if period == "dev" else hold
            record = {"period": period, "metric": metric}
            for q in [5, 25, 50, 75, 95]:
                record[f"p{q}"] = x.quantile(q / 100, interpolation="linear")
            for name in ["A", "B2"]:
                value = observed[name][metric]
                record[name] = value
                record[f"{name}_percentile"] = 100 * x.le(value).mean()
            summary.append(record)
    rows.to_csv(out / "random_paths.csv", index=False)
    pd.DataFrame(summary).to_csv(out / "random_summary.csv", index=False)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    cfg = load()
    results = []
    for period in ("dev", "holdout"):
        results.extend(run(period, prepare(cfg, period), cfg, args.workers))
    publish(results)


if __name__ == "__main__":
    main()
