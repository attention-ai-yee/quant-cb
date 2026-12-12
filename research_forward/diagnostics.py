"""Walk-forward diagnostics on archived observations. No orders, portfolio backtest or signal writers."""

import numpy as np
import pandas as pd
from scipy.optimize import minimize
from scipy.special import expit

from .samples import HORIZONS

TRAIN_WEEKS = 26
TEST_WEEKS = 13
MIN_EVENTS = 5
MIN_POOL = 5
LONGEST = max(HORIZONS)
WEEKS_REQUIRED = TRAIN_WEEKS + 2 * LONGEST + TEST_WEEKS


def regimes(index):
    if (
        not index.index.is_unique
        or not index.index.is_monotonic_increasing
        or not np.isfinite(index).all()
        or not index.gt(0).all()
    ):
        raise ValueError("市场状态的指数输入无效")
    trend = index.pct_change(20, fill_method=None)
    vol = index.pct_change(fill_method=None).rolling(20).std()
    previous = vol.shift(1).expanding(min_periods=40).median()
    label = pd.Series(np.where(trend.ge(0), "up", "down"), index=index.index)
    label = label + np.where(vol.gt(previous), "_high", "_low")
    return pd.DataFrame(
        {
            "trend": trend,
            "vol": vol,
            "prior_median": previous,
            "regime": label.where(previous.notna(), "warmup"),
        }
    )


def ridge_percentile(x, y, test):
    # One unit of mass per week regardless of universe size. Center ranks at 0.5.
    group = y.groupby(level="day")
    n = group.transform("size")
    target = (group.rank(method="average") - 1) / (n - 1) - 0.5
    design = x.to_numpy() - 0.5
    weighted = design.T / n.to_numpy()
    coef = np.linalg.solve(
        weighted @ design + 0.1 * np.eye(x.shape[1]), weighted @ target.to_numpy()
    )
    return 0.5 + (test.to_numpy() - 0.5) @ coef


def credit_probability(x, y, test):
    """Logistic regression, unpenalized intercept and fixed L2 penalty."""
    a = x.to_numpy() - 0.5
    b = y.to_numpy()

    def objective(p):
        z = a @ p[1:] + p[0]
        error = expit(z) - b
        loss = np.logaddexp(0, z).sum() - z @ b + 0.5 * (p[1:] @ p[1:])
        return loss, np.r_[error.sum(), a.T @ error + p[1:]]

    init = np.r_[np.log(b.mean() / (1 - b.mean())), np.zeros(x.shape[1])]
    fit = minimize(objective, init, jac=True, method="L-BFGS-B")
    if not fit.success or not np.isfinite(fit.x).all():
        raise ValueError("信用模型拟合没有收敛")
    return expit((test.to_numpy() - 0.5) @ fit.x[1:] + fit.x[0])


def average_precision(y, prediction):
    if y.sum() == 0 or y.min() == 1:
        return np.nan
    rows = pd.DataFrame({"y": np.asarray(y), "score": np.asarray(prediction)})
    by_score = rows.groupby("score", sort=True).y.agg(["sum", "size"]).iloc[::-1]
    precision = by_score["sum"].cumsum() / by_score["size"].cumsum()
    return float(precision @ by_score["sum"] / y.sum())


def evaluate(archive, labels):
    """An expanding fit for each historical test week. No training on later or unsettled outcomes."""
    market = regimes(archive.index)
    nominal = archive.weeks[TRAIN_WEEKS + LONGEST : -LONGEST]
    nominal = [
        d
        for d in nominal
        if archive.weeks[archive.weeks.get_loc(d) + LONGEST] < archive.sessions[-1]
    ]
    if len(nominal) < TEST_WEEKS:
        raise ValueError("缺少完整的远期验证周")
    details = []
    windows = []
    for task, part in labels.groupby(level="task", sort=True):
        frame = part.droplevel("task")
        if not frame.index.equals(archive.features.sort_index().index):
            raise ValueError(f"{task} 标签与特征未对齐")
        credit = task == "credit_20d"
        usable = frame[frame.realized.notna() & frame.available.notna()]
        enough = usable.groupby(level="day").realized.transform("size").ge(MIN_POOL)
        known = usable.loc[enough]
        for day in nominal:
            train = known[known.available.lt(day)]
            test = known[known.index.get_level_values("day") == day]
            n_weeks = train.index.get_level_values("day").nunique()
            events = (
                train[train.realized.eq(1)].index.get_level_values("code").nunique()
                if credit
                else None
            )
            record = {
                "task": task,
                "day": day,
                "regime": market.at[day, "regime"],
                "train_weeks": n_weeks,
                "train_rows": len(train),
                "newest_label": train.available.max(),
                "positive_codes": events,
                "observations": len(test),
                "status": "ok",
                "ic": np.nan,
                "brier": np.nan,
                "base_brier": np.nan,
                "event_rate": np.nan,
                "average_precision": np.nan,
            }
            windows.append(record)
            if n_weeks < TRAIN_WEEKS:
                record["status"] = "training_pending"
                continue
            if credit and (
                events < MIN_EVENTS or train.realized.eq(0).sum() < MIN_EVENTS
            ):
                record["status"] = "rare_events"
                continue
            if test.empty:
                record["status"] = "cohort_pending_or_too_small"
                continue
            if (
                train.index.get_level_values("day").max() >= day
                or not train.available.max() < day
            ):
                raise ValueError("训练时间越界")
            x = archive.features.loc[train.index]
            fresh = archive.features.loc[test.index]
            values = test.realized
            if credit:
                scores = credit_probability(x, train.realized, fresh)
                record.update(
                    brier=float(np.mean((scores - values) ** 2)),
                    base_brier=float(np.mean((train.realized.mean() - values) ** 2)),
                    event_rate=float(values.mean()),
                    average_precision=average_precision(values, scores),
                )
            else:
                scores = ridge_percentile(x, train.realized, fresh)
                if np.ptp(scores) <= 1e-14 or values.nunique() < 2:
                    record["status"] = "constant_rank"
                else:
                    record["ic"] = float(
                        pd.Series(scores, index=values.index).rank().corr(values.rank())
                    )
            if not np.isfinite(scores).all():
                raise ValueError("非有限的样本外预测")
            details.append(
                test.reset_index().assign(
                    task=task, prediction=scores, regime=record["regime"]
                )
            )
    weekly = pd.DataFrame(windows)
    columns = [
        "day",
        "code",
        "task",
        "prediction",
        "realized",
        "reason",
        "label_end",
        "available",
        "regime",
    ]
    pairs = (
        pd.concat(details, ignore_index=True)[columns]
        if details
        else pd.DataFrame(columns=columns)
    )
    rows = []
    for task, part in weekly.groupby("task"):
        for regime, block in [("all", part), *part.groupby("regime")]:
            valid = block.loc[block.status.eq("ok")]
            ic = valid.ic.dropna()
            rows.append(
                {
                    "task": task,
                    "regime": regime,
                    "eligible_weeks": len(block),
                    "usable_weeks": len(valid),
                    "sufficient": len(valid) >= TEST_WEEKS,
                    "observations": int(valid.observations.sum()),
                    "mean_ic": ic.mean(),
                    "positive_share": ic.gt(0).mean(),
                    "brier": valid.brier.mean(),
                    "base_brier": valid.base_brier.mean(),
                    "event_rate": valid.event_rate.mean(),
                    "average_precision": valid.average_precision.mean(),
                    "mixed_weeks": valid.average_precision.count(),
                }
            )
    return {
        "regimes": market.rename_axis("day").reset_index(),
        "weekly": weekly,
        "forecasts": pairs,
        "summary": pd.DataFrame(rows),
    }


def feature_contributions(archive, booster):
    x = archive.features
    if (
        booster.feature_name() != list(x.columns)
        or not x.index.equals(archive.scores.index)
        or not np.isfinite(x.to_numpy()).all()
        or not np.isfinite(archive.scores).all()
    ):
        raise ValueError("模型特征、次序或封存分数不匹配")
    raw = booster.predict(x, pred_contrib=True, num_threads=1)
    if raw.shape != (len(x), x.shape[1] + 1) or not np.isfinite(raw).all():
        raise ValueError("特征贡献维度或数值不正确")
    error = raw.sum(axis=1) - archive.scores.to_numpy()
    if np.max(np.abs(error)) > 1e-8:
        raise ValueError("特征贡献与基准项之和无法还原归档打分")
    parts = pd.DataFrame(raw[:, :-1], index=x.index, columns=x.columns)
    summary = pd.DataFrame(
        {
            "mean_absolute": parts.abs().mean(),
            "mean": parts.mean(),
            "positive_share": parts.gt(0).mean(),
        }
    ).sort_values("mean_absolute", ascending=False)
    parts = parts.assign(bias=raw[:, -1], archived=archive.scores, residual=error)
    return {
        "score-contributions": parts.reset_index(),
        "score-drivers": summary.rename_axis("feature").reset_index(),
    }


def minimum_variance(returns, current, industries):
    """Continuous diagnostic on the same names. Preserve or improve concentration and ex-ante risk."""
    w = np.asarray(current, dtype=float)
    if (
        len(w) < 2
        or returns.shape != (60, len(w))
        or len(industries) != len(w)
        or not np.isfinite(w).all()
        or (w <= 0).any()
        or w.sum() > 1 + 1e-9
        or not np.isfinite(returns).all()
    ):
        raise ValueError("风险诊断的样本或权重不合规")
    cov = np.cov(returns, rowvar=False)
    cov = 0.5 * cov + 0.5 * np.diag(np.diag(cov))
    if np.diag(cov).min() <= 1e-15:
        raise ValueError("持仓收益方差过低")
    scaled = cov / np.trace(cov)
    sector = pd.get_dummies(pd.Series(industries), dtype=float).to_numpy().T
    sector_cap = (sector @ w).max()
    constraints = [
        {
            "type": "eq",
            "fun": lambda z: z.sum() - w.sum(),
            "jac": lambda z: np.ones_like(z),
        },
        {
            "type": "ineq",
            "fun": lambda z: sector_cap - sector @ z,
            "jac": lambda z: -sector,
        },
    ]
    result = minimize(
        lambda z: z @ scaled @ z,
        w,
        jac=lambda z: 2 * (scaled @ z),
        method="SLSQP",
        bounds=[(0, w.max())] * len(w),
        constraints=constraints,
        options={"maxiter": 500, "ftol": 1e-12},
    )
    if not result.success:
        raise ValueError("风险权重求解未收敛")
    trial = result.x
    if not np.isclose(trial.sum(), w.sum(), atol=1e-8, rtol=0):
        raise ValueError("优化前后仓位不匹配")
    base = np.sqrt(w @ cov @ w)
    vol = np.sqrt(trial @ cov @ trial)
    # With freed risk budget, calculate feasible gross exposure without leverage or concentration creep.
    extra = min(
        base / vol,
        1 / trial.sum(),
        w.max() / trial.max(),
        sector_cap / (sector @ trial).max(),
    )
    adjusted = trial * extra
    if (
        trial.min() < -1e-8
        or vol > base + 1e-8
        or extra < 1 - 1e-8
        or adjusted.sum() > 1 + 1e-8
        or adjusted.max() > w.max() + 1e-8
        or (sector @ adjusted).max() > sector_cap + 1e-8
    ):
        raise ValueError("风险权重违反约束")
    return (
        trial,
        adjusted,
        {
            "vol_actual": base,
            "vol_fixed": vol,
            "vol_scaled": vol * extra,
            "invested": w.sum(),
            "feasible": adjusted.sum(),
            "name_cap": w.max(),
            "sector_cap": sector_cap,
        },
    )


def weight_study(archive):
    diagnostics = []
    exposures = []
    for day, names in archive.weights.items():
        end = archive.sessions.get_loc(day)
        for account, weights in names.items():
            row = {
                "day": day,
                "account": account,
                "names": len(weights),
                "status": "ok",
            }
            diagnostics.append(row)
            if end < 60 or len(weights) < 2:
                row["status"] = "insufficient_history_or_positions"
                continue
            quotes = [archive.quotes.get(c, {}) for c in weights.index]
            sector = [
                history[day].industry if day in history else None for history in quotes
            ]
            if any(pd.isna(i) or not str(i).strip() for i in sector):
                row["status"] = "industry_unknown"
                continue
            values = np.array(
                [
                    [
                        history[t].close
                        if t in history and history[t].vol > 0
                        else np.nan
                        for history in quotes
                    ]
                    for t in archive.sessions[end - 60 : end + 1]
                ]
            )
            if not np.isfinite(values).all() or np.any(values <= 0):
                row["status"] = "incomplete_prices"
                continue
            changes = values[1:] / values[:-1] - 1
            if changes.var(axis=0, ddof=1).min() <= 1e-15:
                row["status"] = "constant_price"
                continue
            trial, adjusted, info = minimum_variance(changes, weights, sector)
            row.update(info)
            for code, industry, actual, fixed, scaled in zip(
                weights.index, sector, weights, trial, adjusted, strict=True
            ):
                exposures.append([day, account, code, industry, actual, fixed, scaled])
    return {
        "risk": pd.DataFrame(
            diagnostics,
            columns=[
                "day",
                "account",
                "names",
                "status",
                "vol_actual",
                "vol_fixed",
                "vol_scaled",
                "invested",
                "feasible",
                "name_cap",
                "sector_cap",
            ],
        ),
        "weights": pd.DataFrame(
            exposures,
            columns=["day", "account", "code", "industry", "actual", "fixed", "scaled"],
        ),
    }
