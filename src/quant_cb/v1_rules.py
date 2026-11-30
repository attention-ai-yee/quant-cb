"""Point-in-time rules for development and daily v1 signals."""

import re
from collections import deque
from datetime import time

import numpy as np
import pandas as pd


def disclosure_days(frame, lag, clock=None, date_col="ann_date"):
    if frame.empty or date_col not in frame:
        return frame
    result = frame.copy()
    dated = pd.to_datetime(result[date_col])
    effective = dated + pd.DateOffset(days=lag)
    if clock is not None and not clock.empty:
        keys = ["ts_code", "ann_date", "is_call"]
        stamps = result.set_index(keys).index.map(clock.set_index(keys).published_at)
        stamp = pd.Series(pd.to_datetime(stamps), index=result.index)
        timed = stamp.notna()
        effective.loc[timed] = stamp[timed].dt.normalize() + pd.to_timedelta(
            stamp[timed].dt.time.gt(time(15)).astype(int),
            unit="D",
        )
    result["available_date"] = (
        pd.concat([effective, pd.to_datetime(result.available_date)], axis=1)
        .max(axis=1)
        .dt.strftime("%Y%m%d")
    )
    return result


def ratio_from_clause(clause):
    text = re.sub(r"\s+", "", str(clause)).replace("％", "%")
    matches = re.findall(
        r"(?:不低于|达到或超过|达到|高于|超过)(?:[^。；;]{0,20}?)转股价(?:格)?(?:的)?(?:[（(]含)?(\d+(?:\.\d+)?)%",
        text,
    )
    values = {float(x) / 100 for x in matches}
    if len(values) == 1 and min(values) > 0:
        return values.pop(), False
    return 1.30, True


def call_window(trading, in_period, hits, releases):
    """One row per exchange session. Count only underlying trading days in the window."""
    window = deque(maxlen=30)
    was_above = False
    last_trigger = -31
    result = np.zeros((len(hits), 4), dtype=bool)
    for i, (traded, active, hit, release) in enumerate(
        zip(trading, in_period, hits, releases)
    ):
        if not active or release:
            window.clear()
            last_trigger = -31
            was_above = False
            continue
        if traded:
            window.append(hit)
        confirmed = window.count(1) >= 15
        unknown = not confirmed and window.count(1) + window.count(-1) >= 15
        trigger = confirmed and not was_above
        if trigger:
            last_trigger = i
        result[i] = (confirmed, i - last_trigger < 30, trigger, unknown)
        was_above = confirmed
    return result


def attach_call_rules(panel, contracts, calls, cfg):
    contracts = contracts.set_index("ts_code")
    ratios = {c: ratio_from_clause(r.call_clause) for c, r in contracts.iterrows()}
    panel["call_ratio"] = panel.code.map({c: v[0] for c, v in ratios.items()})
    panel["ratio_default"] = panel.code.map({c: v[1] for c, v in ratios.items()}).eq(
        True
    )
    panel["call_coverage"] = panel.code.map(contracts.conv_start_date).notna()
    panel["conversion_active"] = panel.day.between(
        pd.to_datetime(panel.code.map(contracts.conv_start_date)),
        pd.to_datetime(panel.code.map(contracts.conv_end_date)),
    )
    releases = (
        calls[calls.is_call.isin(cfg.universe.clear_on_call_status)]
        if not calls.empty
        else calls
    )
    release_days = (
        {
            c: pd.DatetimeIndex(pd.to_datetime(g.available_date))
            for c, g in releases.groupby("ts_code")
        }
        if len(releases)
        else {}
    )
    cols = ["call_satisfied", "call_cooldown", "call_trigger", "call_indeterminate"]
    panel = panel.sort_values(["code", "day"]).reset_index(drop=True)
    flags = np.zeros((len(panel), 4), dtype=bool)
    for code, g in panel.groupby("code", sort=False):
        if code not in ratios:
            continue
        ix = g.index
        traded = g.stock_vol.gt(0)
        # Conversion prices are quoted in fen. Recover the contemporaneous price
        # from unadjusted stock close and same-day conversion value.
        price = (g.implied_conv_price * 100 + 0.5).floordiv(1) / 100
        hits = np.where(
            price.gt(0), (g.stock_price + 1e-9 >= price * g.call_ratio).astype(int), -1
        )
        released = np.zeros(len(g), dtype=bool)
        stamps = release_days.get(code, [])
        positions = pd.DatetimeIndex(g.day).searchsorted(stamps)
        released[positions[positions < len(g)]] = True
        flags[ix] = call_window(traded, g.conversion_active, hits, released)
    panel[cols] = flags
    panel["f11_new_only"] = (
        panel.call_satisfied | panel.call_cooldown | panel.call_indeterminate
    )
    return panel


def estimated_price(clause, par, day, tax):
    if pd.isna(par) or not float(par) > 0:
        raise ValueError("缺少面值，无法估算赎回结算")
    periods = re.findall(
        r"(\d{8})-(\d{8})[，,]\s*票面利率[:：]\s*([\d.]+)%", str(clause)
    )
    prior = [
        (pd.Timestamp(a), pd.Timestamp(b), float(rate))
        for a, b, rate in periods
        if pd.Timestamp(a) <= day
    ]
    if not prior:
        raise ValueError("缺少当年票面利率，无法估算赎回结算")
    start, end, rate = max(prior)
    accrual = (min(day, end + pd.DateOffset(days=1)) - start).days
    return float(par) * (1 + rate / 100 * accrual / 365 * (1 - tax))
