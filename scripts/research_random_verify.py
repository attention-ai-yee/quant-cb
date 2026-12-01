"""Replay fixed random draws with the reference A engine, outside the v1 ledger."""

import argparse
import hashlib
from pathlib import Path

import pandas as pd

from quant_cb.config import load
from quant_cb.engine import simulate
from quant_cb.pit import build, signal_days
from quant_cb.report import annual, drawdown
from quant_cb.store import Store


def replay(period, draws):
    cfg = load()
    holdout = period == "holdout"
    end = cfg.backtest.holdout_end if holdout else cfg.backtest.dev_end
    start = cfg.backtest.holdout_start if holdout else cfg.backtest.dev_start
    store = Store(
        Path("data/window_audit" if holdout else "data/revalidated_dev"), read_only=True
    )
    try:
        market = build(store, cfg, end, holdout=holdout)
    finally:
        store.db.close()
    sessions = market.sessions[market.sessions >= pd.Timestamp(start)]
    weeks = sorted(signal_days(sessions, cfg.strategy.rebalance_freq))
    codes = sorted(market.panel.index.get_level_values("code").unique())
    index = pd.MultiIndex.from_product([weeks, codes], names=["day", "code"])
    cache = {}
    for draw in draws:
        # Convert the SHA ordering to descending integer ranks for model_scores.
        def digest(code, draw=draw):
            return hashlib.sha256(f"20261201:{draw}:{code}".encode("ascii")).digest()[
                :8
            ]

        ranks = {code: -rank for rank, code in enumerate(sorted(codes, key=digest))}
        scores = pd.Series(index.get_level_values("code").map(ranks), index=index)
        result = simulate(
            market, cfg, pool_cache=cache, holdout=holdout, model_scores=scores
        )
        nav = result.nav.nav
        capital = cfg.execution.capital_yuan
        yield {
            "period": period,
            "draw": draw,
            "cagr": annual(nav, capital),
            "max_drawdown": -drawdown(nav, capital).min(),
            "final_nav": nav.iloc[-1],
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("period", choices=("development", "holdout"))
    parser.add_argument("output", type=Path)
    parser.add_argument("--draws", type=int, nargs="+", default=[0, 999])
    args = parser.parse_args()
    pd.DataFrame(replay(args.period, args.draws)).to_csv(args.output, index=False)
