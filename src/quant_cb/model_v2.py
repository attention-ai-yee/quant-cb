"""M5 expanding-window evaluation on development data and conditional final fit."""

import hashlib
import json
import subprocess
import tempfile
from importlib.metadata import version
from pathlib import Path

import numpy as np
import pandas as pd

from .config import load
from .engine import simulate
from .pit import build, signal_days
from .report import annual, drawdown
from .store import Store


def model_digest(spec):
    return hashlib.sha256(
        json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def fit_lightgbm(x, y, spec):
    import lightgbm as lgb

    params = dict(spec["lgbm"])
    rounds = params.pop("n_estimators")
    params.update(num_threads=1, force_col_wise=True, verbosity=-1)
    return lgb.train(params, lgb.Dataset(x, label=y), num_boost_round=rounds)


def training_rows(labels, first_signal, year):
    days = labels.index.get_level_values("day")
    available = labels.label.notna() & (days.year >= 2019) & (days.year < year)
    return available & labels.label_end.lt(first_signal)


def weekly_ic(scores, labels):
    frame = scores.to_frame("prediction").join(labels.label).dropna()
    values = {}
    for day, rows in frame.groupby(level="day"):
        if rows.label.nunique() > 1:
            values[day] = (
                rows.label.rank().corr(rows.prediction.rank())
                if rows.prediction.nunique() > 1
                else np.nan
            )
    return pd.Series(values, dtype=float)


def t_stat(values):
    x = values.dropna()
    sd = x.std(ddof=1)
    return float(x.mean() * np.sqrt(len(x)) / sd) if len(x) > 1 and sd > 0 else None


def ic_summary(series):
    measured = series.dropna()
    return {
        "mean": float(measured.mean()) if len(measured) else None,
        "t": t_stat(measured),
        "positive_share": float(series.gt(0).mean()) if len(series) else None,
        "measured_weeks": len(measured),
        "labelled_weeks": len(series),
    }


def assess(nav, ics, capital, spec):
    week = nav.groupby(nav.index.to_period("W-FRI")).last()
    returns = week.div(week.shift(fill_value=capital)).sub(1)
    metrics = {}
    for name in nav:
        metrics[name] = {
            "cagr": float(annual(nav[name], capital)),
            "drawdown": float(-drawdown(nav[name], capital).min()),
            "weekly_excess_t": t_stat(returns[name] - returns.v1),
            "rank_ic": ic_summary(ics[name]),
        }
    model, base = metrics["LightGBM"], metrics["v1"]
    values = {
        "年化超额": (
            model["cagr"] - base["cagr"],
            ">=",
            spec["adopt_min_excess_vs_v1"],
        ),
        "周度超额 t 值": (model["weekly_excess_t"], ">=", spec["adopt_min_tstat"]),
        "额外最大回撤": (
            model["drawdown"] - base["drawdown"],
            "<=",
            spec["adopt_max_extra_drawdown"],
        ),
        "Rank IC 均值": (model["rank_ic"]["mean"], ">=", spec["adopt_min_rank_ic"]),
        "Rank IC 正值占比": (
            model["rank_ic"]["positive_share"],
            ">=",
            spec["adopt_min_positive_ic_share"],
        ),
    }
    gates = {
        name: {
            "value": v,
            "op": op,
            "limit": limit,
            "pass": v is not None and bool(v <= limit if op == "<=" else v >= limit),
        }
        for name, (v, op, limit) in values.items()
    }
    return metrics, gates, returns


def write_report(path, summary):
    def display(v, pct=False):
        return "无有效观测" if v is None else format(v, ".2%" if pct else ".4f")

    admitted = summary["admitted"]
    lines = [
        "# M5 开发期滚动检验",
        "",
        "2021–2023 年三个组合从相同的 20,000 元现金、空仓开始。沪市万二、深市千一，每笔最低 1 元，单边滑点 0.10%。只更换信号日排序。",
        "",
        "**五项全部通过，冻结模型带入留出期。**"
        if admitted
        else "**五项未全部通过，留出期只验证 v1。**",
        "",
        "| 模型 | 年化收益 | 最大回撤 | 周超额 t | Rank IC 均值 | IC t | IC 正值周占比 | 有效 IC 周 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for name, m in summary["metrics"].items():
        ic = m["rank_ic"]
        lines.append(
            f"| {name} | {display(m['cagr'], True)} | {display(m['drawdown'], True)} | {display(m['weekly_excess_t'])} | {display(ic['mean'])} | {display(ic['t'])} | {display(ic['positive_share'], True)} | {ic['measured_weeks']} |"
        )
    lines += ["", "| 第 6.8 节条件 | 实测 | 冻结门槛 | 判定 |", "|---|---:|---:|---|"]
    for key, g in summary["gates"].items():
        pct = key in {"年化超额", "额外最大回撤", "Rank IC 正值占比"}
        lines.append(
            f"| {key} | {display(g['value'], pct)} | {g['op']} {display(g['limit'], pct)} | {'通过' if g['pass'] else '不通过'} |"
        )
    lines += [
        "",
        "| 预测年 | 首个信号日 | 训练行 | 清洗重叠行 | 预测合格券次 |",
        "|---|---|---:|---:|---:|",
    ]
    for fold in summary["folds"]:
        lines.append(
            "| {year} | {first} | {train} | {purged} | {predict} |".format(**fold)
        )
    lines += [
        "",
        "Rank IC 是同一信号日合格池内，分数与可观测标签的 Spearman 相关。正值占比的分母为标签可比较的全部周数，预测分数为常数的周不算正值。IC 均值和 t 值只使用可计算的周。t 值为样本均值除以样本标准误，周超额取两个组合各自周收益的差。",
        "",
        "截面特征缺失填 0.5。下表列出单日合格池内原始缺失比例超过 5% 的特征。",
    ]
    if summary["missing_alerts"]:
        lines += ["", "| 特征 | 超过 5% 的信号日 | 最高缺失占比 |", "|---|---:|---:|"]
        for name, item in summary["missing_alerts"].items():
            lines.append(f"| {name} | {item['sessions']} | {item['maximum']:.2%} |")
    else:
        lines.append("没有特征达到缺失告警条件。")
    lines += [
        "",
        f"开发切片 SHA-256 `{summary['data_hash']}`  ",
        f"模型配置 SHA-256 `{summary['model_config_hash']}`  ",
        "[逐周 IC](rank_ic.csv) · [逐日净值](nav.csv) · [周收益](weekly_returns.csv) · [特征缺失](missing.csv) · [样本与标签](samples.csv) · [滚动预测](predictions.csv) · [运行登记](summary.json)",
    ]
    (path / "report.md").write_text("\n".join(lines) + "\n", encoding="utf8")


def evaluate_development(reference, output):
    from sklearn.linear_model import Ridge

    from .model_features import features
    from .model_samples import development_labels

    cfg = load()
    spec = cfg.model_v2
    ref = json.loads(Path(reference).read_text(encoding="utf8"))
    if (
        ref.get("selected") != "A"
        or not ref.get("passed")
        or ref["config_hash"] != cfg.digest()
    ):
        raise ValueError("M5 需要本轮开发期全部通过的 A 及相同配置")
    output = Path(output)
    if output.exists():
        raise ValueError("M5 开发期检验已登记，禁止重复拟合")
    output.parent.mkdir(parents=True, exist_ok=True)
    store = Store(Path("data/revalidated_dev"), read_only=True)
    try:
        until = cfg.guard(cfg.backtest.dev_end)
        max_day = store.db.execute("select max(trade_date) from cb_daily").fetchone()[0]
        if max_day != until.strftime("%Y%m%d"):
            raise ValueError("M5 只接受截至开发期末的物理切片")
        market = build(store, cfg, until)
        if market.snapshot != ref["data_hash"]:
            raise ValueError("数据与已复核的 D0–D7 运行不一致")
        days = market.sessions[market.sessions >= pd.Timestamp(cfg.backtest.dev_start)]
        signals = pd.DatetimeIndex(
            sorted(signal_days(days, cfg.strategy.rebalance_freq))
        )
        x, missing, retention = features(store, market, cfg, signals)
        labels = development_labels(market, cfg, x)
    finally:
        store.db.close()
    if not labels.index.equals(x.index):
        raise ValueError("样本与标签未对齐")
    y = labels.label
    all_x = pd.concat([x, retention], verify_integrity=True).sort_index()
    prediction = pd.DataFrame(
        index=all_x.index, columns=["LightGBM", "Ridge"], dtype=float
    )
    folds = []
    for year in spec["walk_forward_test_years"]:
        first = signals[signals.year == year][0]
        train = training_rows(labels, first, year)
        oos = all_x.index.get_level_values("day").year == year
        gbm = fit_lightgbm(x.loc[train], y.loc[train], spec)
        ridge = Ridge(alpha=spec["ridge_alpha"]).fit(x.loc[train], y.loc[train])
        prediction.loc[oos, "LightGBM"] = gbm.predict(all_x.loc[oos], num_threads=1)
        prediction.loc[oos, "Ridge"] = ridge.predict(all_x.loc[oos])
        candidate = y.notna() & (x.index.get_level_values("day").year < year)
        folds.append(
            {
                "year": year,
                "first": str(first.date()),
                "train": int(train.sum()),
                "purged": int((candidate & ~train).sum()),
                "predict": int((x.index.get_level_values("day").year == year).sum()),
            }
        )
    prediction = prediction.dropna()
    comparison = cfg.model_copy(deep=True)
    comparison.backtest.dev_start = days[
        days.year == spec["walk_forward_test_years"][0]
    ][0].date()
    cache, nav, ledgers = {}, {}, {}
    for model in ("v1", "Ridge", "LightGBM"):
        scores = None if model == "v1" else prediction[model]
        result = simulate(market, comparison, pool_cache=cache, model_scores=scores)
        nav[model] = result.nav.set_index("day").nav
        ledgers[model] = result.trades
    daily = pd.DataFrame(nav)
    # The negative of A's cheapness score orders expected returns high-to-low.
    eligible = prediction.index.intersection(x.index)
    one = market.panel.loc[eligible]
    scores = prediction.loc[eligible].assign(v1=-(one.close + one.premium))
    ics = {k: weekly_ic(scores[k], labels) for k in scores}
    metrics, gates, weekly = assess(daily, ics, cfg.execution.capital_yuan, spec)
    admitted = all(g["pass"] for g in gates.values())
    alerts = missing.loc[missing.over_threshold].groupby("feature").missing_share
    summary = {
        "admitted": admitted,
        "data_hash": market.snapshot,
        "model_config_hash": model_digest(spec),
        "model_config": spec,
        "folds": folds,
        "metrics": metrics,
        "gates": gates,
        "missing_alerts": {
            name: {"sessions": len(values), "maximum": float(values.max())}
            for name, values in alerts
        },
        "compared_with": Path(reference).name,
        "code_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
        "versions": {
            k: version(k) for k in ["lightgbm", "scikit-learn", "pandas", "numpy"]
        },
    }
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        dest = Path(temp) / "result"
        dest.mkdir()
        if admitted:
            valid = y.notna() & labels.label_end.le(pd.Timestamp(until))
            model = fit_lightgbm(x.loc[valid], y.loc[valid], spec)
            artifact = dest / "lightgbm.txt"
            model.save_model(str(artifact))
            summary.update(
                frozen_rows=int(valid.sum()),
                model_hash=hashlib.sha256(artifact.read_bytes()).hexdigest(),
            )
        daily.to_csv(dest / "nav.csv", index_label="day")
        weekly.to_csv(dest / "weekly_returns.csv", index_label="week")
        pd.DataFrame(ics).to_csv(dest / "rank_ic.csv", index_label="day")
        labels.to_csv(dest / "samples.csv")
        scores.to_csv(dest / "predictions.csv")
        missing.to_csv(dest / "missing.csv")
        for name, t in ledgers.items():
            t.to_csv(dest / (name + "-trades.csv"), index=False)
        (dest / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False),
            encoding="utf8",
        )
        write_report(dest, summary)
        dest.rename(output)
    return summary
