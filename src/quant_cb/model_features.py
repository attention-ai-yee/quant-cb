"""Chapter 6.4 development features. F11 retention rows never enter the fit."""

import numpy as np
import pandas as pd

from .strategy import universe


def valuation_residual(frame, eligible, settings):
    """Fit same-day log price/parity on eligible bonds and score all complete rows."""
    raw = (
        pd.DataFrame(
            {
                "target": np.log(
                    frame.price.where(frame.price.gt(0))
                    / frame.parity.where(frame.parity.gt(0))
                ),
                "ln_parity": np.log(frame.parity.where(frame.parity.gt(0))),
                "years_left": frame.years_left,
                "rating_num": frame.rating_num,
                "stk_vol_60d": frame.stk_vol_60d,
            }
        )
        .astype(float)
        .replace([np.inf, -np.inf], np.nan)
    )
    out = pd.Series(np.nan, index=frame.index, dtype=float)
    fit = raw.loc[eligible]
    if len(fit) < settings["min_bonds"]:
        return out
    low, high = settings["winsorize"]
    bounds = fit.quantile([low, high])
    clipped = raw.clip(bounds.iloc[0], bounds.iloc[1], axis="columns")
    complete = clipped.loc[eligible].dropna()
    regressors = settings["regressors"]
    if len(complete) < len(regressors) + 1:
        return out
    train = complete[regressors].assign(intercept=1.0)
    coefficients = np.linalg.lstsq(train, complete.target, rcond=None)[0]
    predictors = clipped[regressors].assign(intercept=1.0)
    return clipped.target - predictors @ coefficients


def _stock_history(store, sessions):
    """Use market-session lags; missing rows never shorten the lookback."""
    first, last = (d.strftime("%Y%m%d") for d in (sessions[0], sessions[-1]))
    tables = store.tables()
    adjusted = pd.DataFrame(index=sessions, dtype=float)
    if {"daily", "adj_factor"} <= tables:
        series = []
        for table, field in (("daily", "close"), ("adj_factor", "adj_factor")):
            rows = store.read(table, last, first)
            if rows.empty:
                break
            rows = rows.loc[:, ["trade_date", "ts_code", field]].copy()
            rows["trade_date"] = pd.to_datetime(rows.trade_date)
            wide = rows.pivot(
                index="trade_date", columns="ts_code", values=field
            ).reindex(sessions)
            series.append(wide.where(wide.gt(0)))
        if len(series) == 2:
            adjusted = series[0] * series[1]
    returns = adjusted.pct_change(fill_method=None)
    return {
        "stk_ret_20d": adjusted / adjusted.shift(20) - 1,
        "stk_ret_60d": adjusted / adjusted.shift(60) - 1,
        "stk_vol_60d": returns.rolling(60, min_periods=60).std(ddof=1) * np.sqrt(252),
    }


def _percentiles(raw, eligible, missing_fill):
    """Place held-only values on the frozen eligible empirical rank scale."""
    result = pd.DataFrame(missing_fill, index=raw.index, columns=raw.columns)
    for name, values in raw.items():
        reference = values.loc[eligible].dropna().sort_values()
        if reference.empty:
            continue
        ranks = (
            (reference.rank() - 1) / (len(reference) - 1)
            if len(reference) > 1
            else reference * 0 + 0.5
        )
        result.loc[reference.index, name] = ranks
        extra = values[~values.index.isin(eligible)].dropna()
        if not extra.empty:
            knots = ranks.groupby(reference).mean()
            result.loc[extra.index, name] = np.interp(
                extra,
                knots.index.to_numpy(),
                knots.to_numpy(),
                left=0.0,
                right=1.0,
            )
    return result


def features(store, market, cfg, signal_dates):
    """Return eligible ranks, daily eligible raw missingness, and F11-only ranks."""
    model = cfg.model_v2
    names = [name for group in model["features"].values() for name in group]
    dates = pd.DatetimeIndex(signal_dates).sort_values()
    empty_index = pd.MultiIndex.from_arrays([[], []], names=["day", "code"])
    empty = pd.DataFrame(index=empty_index, columns=names, dtype=float)
    missing_cols = [
        "day",
        "feature",
        "eligible_count",
        "missing_count",
        "missing_share",
        "over_threshold",
    ]
    if dates.empty:
        return empty, pd.DataFrame(columns=missing_cols), empty.copy()
    cfg.guard(dates[-1].date())
    if not dates.is_unique or not dates.isin(market.sessions).all():
        raise ValueError("特征日期必须为不重复的交易日")
    sessions = market.sessions
    start = max(0, sessions.get_loc(dates[0]) - 60)
    stock = _stock_history(store, sessions[start : sessions.get_loc(dates[-1]) + 1])
    rating = {name: i for i, name in enumerate(cfg.universe.rating_order, 1)}
    eligible_ranks, retention_ranks, missing = {}, {}, []
    for day in dates:
        pool = universe(market.slice(day), cfg)
        eligible = pool.index[pool.eligible]
        retention = pool.index[pool.f11_new_only & pool.reasons.eq("F11")]
        view = pool.loc[eligible.append(retention)]
        # cb_value is the day's unadjusted conversion value. Only trend uses
        # the adjustment factor. avg_amount is in 万元 and remain_yi in 亿元.
        raw = pd.DataFrame(
            {
                "price": view.close,
                "premium": view.premium,
                "bond_premium": view.bond_over_rate,
                "parity": view.cb_value,
                "years_left": view.years_left,
                "rating_num": view.rating.map(rating),
                "log_size": np.log(view.remain_yi.where(view.remain_yi.gt(0))),
                "turnover_20d": view.avg_amount
                * 1e4
                / (view.remain_yi * 1e8 * view.close / 100),
            }
        )
        for name, history in stock.items():
            raw[name] = view.issuer.map(history.loc[day])
        raw["val_dev"] = valuation_residual(raw, eligible, model["val_dev"])
        raw = raw[names].replace([np.inf, -np.inf], np.nan)
        counts = raw.loc[eligible].isna().sum()
        for name, count in counts.items():
            share = count / len(eligible) if len(eligible) else np.nan
            missing.append(
                [
                    day,
                    name,
                    len(eligible),
                    count,
                    share,
                    bool(share > model["max_missing_share"]),
                ]
            )
        ranks = _percentiles(raw, eligible, model["missing_fill"])
        eligible_ranks[day] = ranks.loc[eligible].sort_index()
        retention_ranks[day] = ranks.loc[retention].sort_index()
    return (
        pd.concat(eligible_ranks, names=["day", "code"]),
        pd.DataFrame(missing, columns=missing_cols),
        pd.concat(retention_ranks, names=["day", "code"]),
    )
