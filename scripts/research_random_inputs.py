"""Prepare read-only daily inputs for the fixed-score placebo diagnostic."""

from pathlib import Path

import numpy as np
import pandas as pd

from quant_cb.engine import executable
from quant_cb.pit import build, signal_days
from quant_cb.settlement import SettlementDataError, terminal_settlement
from quant_cb.store import Store
from quant_cb.strategy import event_reasons, universe


def prepare(cfg, period):
    out_of_sample = period == "holdout"
    start, end = (
        (cfg.backtest.holdout_start, cfg.backtest.holdout_end)
        if out_of_sample
        else (cfg.backtest.dev_start, cfg.backtest.dev_end)
    )
    store = Store(
        Path("data/window_audit" if out_of_sample else "data/revalidated_dev"),
        read_only=True,
    )
    try:
        market = build(store, cfg, end, holdout=out_of_sample)
    finally:
        store.db.close()
    expected = (
        "43c2a1ab019241c50ddff386f915b306964ca58b0ff2a369c90b6d77fa38da85"
        if out_of_sample
        else "01e4734d6412c519742173bfcf5fc3bf2c07d1cb3cde06c7fc1cbc78baf1ac4e"
    )
    if market.snapshot != expected:
        raise ValueError("Research snapshot mismatch")
    dts = market.sessions[
        (market.sessions >= pd.Timestamp(start))
        & (market.sessions <= pd.Timestamp(end))
    ]
    signals = signal_days(dts, cfg.strategy.rebalance_freq)
    codes = sorted(market.panel.index.get_level_values("code").unique())
    idx = {code: j for j, code in enumerate(codes)}
    size = len(dts), len(codes)
    masks = {
        k: np.zeros(size, dtype=np.bool_)
        for k in ["exists", "buy", "sell", "event", "blocked", "eligible", "keep_only"]
    }
    prices = {
        k: np.full(size, np.nan, dtype=float)
        for k in ["open", "close", "a_score", "settle"]
    }
    identifiers = {k: np.full(size, -1, dtype=np.int32) for k in ["industry", "issuer"]}
    labels = {k: {} for k in identifiers}
    date_index = {day: i for i, day in enumerate(dts)}
    max_bonds = cfg.execution.lot_bonds * cfg.strategy.max_lots_per_bond
    last_marks = np.full(len(codes), np.nan)
    for d, day in enumerate(dts):
        frame = market.slice(day)
        cols = [idx[c] for c in frame.index]
        masks["exists"][d, cols] = True
        prices["open"][d, cols] = frame.open
        prices["close"][d, cols] = frame.close.where(
            (frame.vol > 0) & (frame.close > 0)
        )
        last_marks = np.where(
            np.isfinite(prices["close"][d]), prices["close"][d], last_marks
        )
        masks["blocked"][d, cols] = frame.f11_new_only
        for j, row in zip(cols, frame.itertuples()):
            masks["buy"][d, j] = executable(row, True, cfg)
            masks["sell"][d, j] = executable(row, False, cfg)
            masks["event"][d, j] = bool(event_reasons(row, cfg))
            if (
                row.terminal_kind == "restructuring"
                or row.redemption
                or row.terminal
                or row.delist_today
            ):
                try:
                    outcome = terminal_settlement(
                        market, cfg, row, row.Index, day, max_bonds, last_marks[j]
                    )
                    if outcome is not None:
                        prices["settle"][d, j] = outcome.price
                except SettlementDataError:
                    # An incomplete contract matters only if a path actually holds it.
                    prices["settle"][d, j] = -np.inf
        if day in signals:
            pool = universe(frame, cfg).reindex(frame.index)
            masks["eligible"][d, cols] = pool.eligible
            masks["keep_only"][d, cols] = pool.reasons.eq("F11") & pool.f11_new_only
            prices["a_score"][d, cols] = pool.close + pool.premium
            for key, column in identifiers.items():
                mapping = labels[key]
                column[d, cols] = [
                    mapping.setdefault(v, len(mapping)) if pd.notna(v) else -1
                    for v in frame[key]
                ]
    coupons = [
        (date_index[c.record_date], idx[c.ts_code], date_index[c.pay_date], c.gross)
        for c in market.coupons.itertuples()
        if c.ts_code in idx and c.record_date in date_index and c.pay_date in date_index
    ]
    return dict(
        **masks,
        **prices,
        **identifiers,
        codes=np.array(codes),
        days=np.array(dts, dtype="datetime64[D]"),
        signal=np.array(dts.isin(signals)),
        coupons=np.array(coupons, dtype=float).reshape(-1, 4),
    )
