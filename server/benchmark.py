"""Offline scaling check. Only generated prices and scores, no provider or publisher."""

import argparse
import gc
import hashlib
import importlib.util
import json
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from quant_cb.config import load
from quant_cb.demo import demo_market
from quant_cb.pit import Market
from quant_cb.strategy import universe


def fixture(cfg, n, size):
    exemplar = demo_market(cfg)
    snapshot = exemplar.slice("2019-01-04").assign(bond_over_rate=0.0)
    eligible = universe(snapshot, cfg).eligible
    sample = snapshot[eligible].iloc[[0]]
    codes = [f"113{i:03d}.SH" if i % 2 else f"123{i:03d}.SZ" for i in range(size)]
    sessions = pd.bdate_range("2030-01-03", periods=n + 2)
    dates = sessions[1:-1]
    index = pd.MultiIndex.from_product([dates, codes], names=["day", "code"])
    frame = sample.iloc[np.zeros(len(index), dtype=int)].set_axis(index)
    frame["issuer"] = np.tile(codes, n)
    frame["exchange"] = np.tile([c[-2:] for c in codes], n)
    frame["industry"] = np.tile([f"industry{i % 23}" for i in range(size)], n)
    rng = np.random.default_rng(31)
    prices = 112 + np.arange(size) % 15 + rng.normal(0, 0.9, (n, size))
    frame["close"] = prices.ravel()
    frame["open"] = frame.close + 0.02
    frame["pre_close"] = np.roll(prices, 1, axis=0).ravel()
    scores = pd.Series(rng.random(len(frame)), index=index)
    return Market(
        sessions,
        frame,
        pd.DataFrame({cfg.backtest.benchmark_index: 400.0}, index=sessions),
        exemplar.coupons.iloc[:0],
        "synthetic",
        "generated",
    ), scores


def run(engine, cfg, market, scores, cache=None):
    dates = market.sessions[1:-1]
    opts = {} if cache is None else {"cache_dir": cache}
    gc.collect()
    start = time.monotonic()
    result = engine.run_all(
        market,
        cfg,
        dates[0],
        dates[-1],
        market.sessions,
        scores,
        random_workers=2,
        ledger_since=dates[-2],
        **opts,
    )
    seconds = time.monotonic() - start
    digest = hashlib.sha256()
    for item in [
        result["random"],
        *(
            frame
            for account in result["accounts"].values()
            for frame in (
                account.nav,
                account.trades,
                account.holdings,
                account.orders,
                account.events,
                account.cashflows,
            )
        ),
    ]:
        digest.update(item.to_csv(index=False, lineterminator="\n").encode())
    if len(result["random"]) != 4000 or len(result["accounts"]) != 12:
        raise ValueError("incomplete synthetic ledger")
    return seconds, digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reference", type=Path, help="local trusted earlier forward_engine.py"
    )
    parser.add_argument("--sessions", type=int, nargs="+", default=[21, 63, 126, 252])
    parser.add_argument("--size", type=int, default=310)
    opt = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    import forward_engine as current

    previous = current
    if opt.reference:
        spec = importlib.util.spec_from_file_location("previous_engine", opt.reference)
        previous = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(previous)
    cfg = load()
    with TemporaryDirectory() as tmp:
        for n in opt.sessions:
            market, scores = fixture(cfg, n, opt.size)
            cache = Path(tmp)
            current.fixed_rankings(sorted(market.panel.index.levels[1]), cache)
            # Warm up Numba before timing either implementation.
            if n == opt.sessions[0]:
                run(current, cfg, market, scores, cache)
            baseline, expected = run(previous, cfg, market, scores)
            elapsed, actual = run(current, cfg, market, scores, cache)
            if actual != expected:
                raise ValueError(f"synthetic replay differs at {n} sessions")
            record = dict(
                sessions=n,
                instruments=opt.size,
                baseline=round(baseline, 3),
                optimized=round(elapsed, 3),
                sha256=actual,
            )
            try:
                import psutil

                m = psutil.Process().memory_info()
                record["peak_rss_mib"] = round(m.peak_wset / 2**20, 1)
            except (ImportError, AttributeError):
                if sys.platform.startswith("linux"):
                    import resource

                    record["peak_rss_mib"] = round(
                        resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1
                    )
            print(json.dumps(record), flush=True)


if __name__ == "__main__":
    main()
