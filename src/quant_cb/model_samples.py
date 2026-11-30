"""Executable open-to-open sample outcomes, for development data only."""

from itertools import pairwise

import numpy as np
import pandas as pd

from .engine import executable
from .pit import signal_days
from .settlement import terminal_settlement


def development_labels(market, cfg, features):
    """Label the supplied eligible (signal day, code) rows without reading beyond development."""
    cfg.guard(market.sessions[-1].date())
    index = features.index
    if list(index.names) != ["day", "code"] or not index.is_unique:
        raise ValueError("样本必须使用唯一的 day、code 索引")
    days = market.sessions[market.sessions >= pd.Timestamp(cfg.backtest.dev_start)]
    signals = sorted(signal_days(days, cfg.strategy.rebalance_freq))
    if not index.get_level_values("day").isin(signals).all():
        raise ValueError("样本包含开发期信号日之外的日期")
    positions = {day: i for i, day in enumerate(days)}
    next_signal = dict(pairwise(signals))
    coupons = {}
    for row in market.coupons.itertuples():
        coupons.setdefault((row.ts_code, row.record_date), []).append(row)
    outcome = {}
    for code, group in features.groupby(level="code", sort=False):
        history = market.panel.xs(code, level="code")
        quotes = {r.Index: r for r in history.itertuples()}
        for signal, _ in group.index:
            start = positions[signal] + 1
            end = (
                positions[next_signal[signal]] + 1
                if signal in next_signal
                else len(days)
            )
            if start >= len(days):
                outcome[(signal, code)] = (np.nan, days[-1], "window_censored")
                continue
            entry = quotes.get(days[start])
            if not executable(entry, True, cfg):
                outcome[(signal, code)] = (np.nan, days[start], "entry_untradable")
                continue
            cost = entry.open
            mark = cost
            income = 0.0
            known = days[start]
            value, reason = (
                np.nan,
                "window_censored" if end >= len(days) else "exit_untradable",
            )
            for j in range(start, len(days)):
                day = days[j]
                row = quotes.get(day)
                if row is None:
                    raise ValueError(f"{code} 样本持有期缺少行情日或终止记录")
                if j >= end and executable(row, False, cfg):
                    value = row.open
                    reason = "open_to_open" if j == end else "delayed_open"
                    break
                # Registration is after opening trades. A holder who sells at
                # the open on the record date is not owed that coupon.
                for coupon in coupons.get((code, day), []):
                    income += coupon.gross * (1 - cfg.execution.coupon_tax_rate)
                    known = max(known, coupon.pay_date)
                if row.close > 0 and row.vol > 0:
                    mark = row.close
                # An individual bond's return is measured on one bond. The
                # portfolio enforces the claim cap using its actual quantity.
                paid = terminal_settlement(market, cfg, row, code, day, 1, mark)
                if paid is not None:
                    value, reason = paid.price, paid.kind
                    break
            resolved = max(day, known)
            if resolved > days[-1]:
                value, reason, resolved = np.nan, "window_censored", days[-1]
            ret = (value + income) / cost - 1 if pd.notna(value) else np.nan
            outcome[(signal, code)] = (ret, resolved, reason)
    result = pd.DataFrame(
        [outcome[k] for k in index],
        index=index,
        columns=["label_return", "label_end", "label_reason"],
    )
    valid = result.label_return.groupby(level="day")
    count = valid.transform("count")
    result["label"] = (
        (valid.rank(method="average") - 1) / (count - 1).where(count.gt(1))
    ).where(count.ne(1) | result.label_return.isna(), 0.5)
    # A realised return alone does not fix a cross-sectional percentile.
    # Every included/excluded observation for the date must first be known.
    rank_end = result.label_end.groupby(level="day").transform("max")
    result.loc[result.label.notna(), "label_end"] = rank_end[result.label.notna()]
    return result[["label", "label_return", "label_end", "label_reason"]]
