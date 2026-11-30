"""Verify the registered development fills and portfolios from saved files."""

import json
import random
from pathlib import Path

import akshare as ak
import duckdb
import numpy as np
import pandas as pd
import requests
import yaml

RUNS = Path("runs")
OUT = Path("docs/presign")
SUMMARY = RUNS / "development-bb9d5eae4f5a.json"
SEED = 20261130


def quote(code, day):
    symbol, exchange = code.split(".")
    compact = day.replace("-", "")
    params = {
        "secid": ("1." if exchange == "SH" else "0.") + symbol,
        "klt": 101,
        "fqt": 0,
        "beg": compact,
        "end": compact,
        "fields1": "f1,f2,f3",
        "fields2": "f51,f52,f53",
    }
    url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    try:
        data = requests.get(url, params=params, timeout=10).json()["data"]
        (record,) = data["klines"]
        date, opening, closing = record.split(",")
        if (data["code"], date) != (symbol, day):
            raise RuntimeError("东财代码或日期不符")
        primary = float(opening)
        source = "东方财富日K"
        open_url = requests.Request("GET", url, params=params).prepare().url
    except (requests.RequestException, ValueError, TypeError, KeyError):
        ident = exchange.lower() + symbol
        history = ak.bond_cb_daily_sina(ident)
        [bar] = history.loc[history.date.astype(str).eq(day)].to_dict("records")
        primary, closing = float(bar["open"]), float(bar["close"])
        source = "新浪日K"
        open_url = (
            f"https://finance.sina.com.cn/realstock/company/{ident}/hisdata/klc_kl.js"
        )
    valuation = requests.get(
        "https://datacenter-web.eastmoney.com/api/data/v1/get",
        params={
            "reportName": "RPTA_WEB_KZZ_LS",
            "columns": "DATE,ZCODE,FCLOSE",
            "filter": f"""(ZCODE="{symbol}")(DATE='{day}')""",
        },
        timeout=12,
    )
    [record] = valuation.json()["result"]["data"]
    if (record["DATE"][:10], record["ZCODE"]) != (day, symbol):
        raise ValueError("东财估值记录与样本不符")
    ident = exchange.lower() + symbol
    second = requests.get(
        "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
        params={"param": f"{ident},day,{day},{day},10,"},
        timeout=10,
    )
    [other] = second.json()["data"][ident]["day"]
    if other[0] != day or abs(float(other[1]) - primary) > 0.00001:
        raise ValueError(f"外部开盘价冲突 {code} {day}")
    if exchange == "SH":
        exchange_bar = requests.get(
            f"https://yunhq.sse.com.cn:32042/v1/sh1/dayk/{symbol}",
            params={"select": "date,open,close", "begin": compact, "end": compact},
            timeout=10,
        )
        data = exchange_bar.json()
        [(date, official_open, official_close)] = data["kline"]
        valid_identity = (data["code"], str(date)) == (symbol, compact)
    else:
        exchange_bar = requests.get(
            "https://www.szse.cn/api/report/ShowReport/data",
            params={
                "CATALOGID": "1815_stock_bond",
                "SHOWTYPE": "JSON",
                "TABKEY": "tab1",
                "txtDMorJC": symbol,
                "txtBeginDate": day,
                "txtEndDate": day,
            },
            timeout=10,
        )
        [report] = exchange_bar.json()
        [bar] = report["data"]
        valid_identity = (bar["zqdm"], bar["jyrq"]) == (symbol, day)
        official_open, official_close = float(bar["ks"]), float(bar["ss"])
    if not valid_identity or not np.allclose(
        [official_open, official_close], [primary, float(closing)], rtol=0, atol=1e-6
    ):
        raise ValueError(f"交易所开盘或收盘与外部日线冲突 {code} {day}")
    return {
        "external_open": primary,
        "external_close": float(closing),
        "open_source": source,
        "tencent_open": float(other[1]),
        "tencent_close": float(other[2]),
        "tencent_url": second.url,
        "exchange_open": official_open,
        "exchange_close": official_close,
        "exchange_url": exchange_bar.url,
        "open_url": open_url,
        "em_close": record["FCLOSE"],
        "close_url": valuation.url,
    }


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    summary = json.loads(SUMMARY.read_text(encoding="utf8"))
    dirs = {k: RUNS / summary["runs"][k]["run"] for k in ("A", "price", "premium")}
    trades = pd.read_csv(dirs["A"] / "trades.csv")
    indexes = sorted(random.Random(SEED).sample(range(len(trades)), 10))
    slip = json.loads((dirs["A"] / "meta.json").read_text(encoding="utf8"))["costs"][
        "slippage"
    ]
    execution = yaml.safe_load((dirs["A"] / "config.yaml").read_text(encoding="utf8"))[
        "execution"
    ]
    rows = []
    with duckdb.connect("data/quant_cb.duckdb", read_only=True) as db:
        for i in indexes:
            row = trades.iloc[i]
            day, code = row.day, row.code
            [bar] = db.execute(
                "select open, close from cb_daily where ts_code=? and trade_date=?",
                [code, day.replace("-", "")],
            ).fetchall()
            compact = day.replace("-", "")
            [(request_id,)] = db.execute(
                "select id from requests where api='cb_daily' and json_extract_string(params, '$.trade_date')=?",
                [compact],
            ).fetchall()
            [raw] = pd.read_parquet(
                Path("data/raw/cb_daily") / (request_id + ".parquet"),
                columns=["open", "close"],
                filters=[("ts_code", "=", code), ("trade_date", "=", compact)],
            ).to_dict("records")
            q = quote(code, day)
            multiplier = 1 + (slip if row.side == "buy" else -slip)
            expected = q["external_open"] * multiplier
            if (raw["open"], raw["close"]) != bar or not np.isclose(
                row.price, bar[0] * multiplier, rtol=0, atol=1e-8
            ):
                raise ValueError(f"供应商归档、数据库或模拟成交价不一致 {code} {day}")
            bonds = row.lots * execution["lot_bonds"]
            if not np.allclose(
                [q["tencent_close"], q["external_close"]],
                q["em_close"],
                rtol=0,
                atol=1e-6,
            ):
                raise ValueError(f"外部收盘价不一致 {code} {day}")
            rows.append(
                dict(
                    trade_number=i + 1,
                    day=day,
                    code=code,
                    side=row.side,
                    db_open=bar[0],
                    **q,
                    open_diff=round(bar[0] - q["external_open"], 8),
                    db_close=bar[1],
                    close_diff=round(bar[1] - q["em_close"], 8),
                    raw_request_id=request_id,
                    raw_open=raw["open"],
                    raw_close=raw["close"],
                    quantity=bonds,
                    fill=row.price,
                    expected_fill=expected,
                    fill_diff=round(row.price - expected, 8),
                    gross_amount_diff=round((row.price - expected) * bonds, 8),
                )
            )
        names = dict(
            db.execute("select ts_code,bond_short_name from cb_basic").fetchall()
        )
    samples = pd.DataFrame(rows)
    samples.to_csv(OUT / "fills.csv", index=False, encoding="utf-8-sig")
    navs = {k: pd.read_csv(p / "nav.csv").set_index("day") for k, p in dirs.items()}
    nav = navs["A"].nav
    draw = nav / nav.cummax().clip(lower=execution["capital_yuan"]) - 1
    trough = draw.idxmin()
    peak = nav.loc[:trough][nav.loc[:trough].eq(nav.loc[:trough].max())].index[-1]
    recovery = nav[(nav.index > trough) & (nav >= nav[peak])].index
    assert np.isclose(-draw[trough], summary["runs"]["A"]["max_drawdown"])
    lines = [
        "# 签字前开发期核对",
        "",
        f"从已登记的 A 实资运行的 {len(trades)} 笔成交中，按 trades.csv 原始行序无放回抽样。固定 Python random 种子 {SEED}。差值均为本地减外部，单位元/张。",
        "",
        "| 成交日 | 转债 | 方向 | 库内开盘 | 外部开盘 | 开盘差 | 模拟成交 | 同滑点成交价差 | 开盘来源 |",
        "|---|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for r in samples.itertuples():
        exchange_name = "上交所" if r.code.endswith(".SH") else "深交所"
        sources = f"{exchange_name}、{r.open_source}、腾讯"
        lines.append(
            f"| {r.day} | {r.code} | {'买' if r.side == 'buy' else '卖'} | {r.db_open:.3f} | {r.external_open:.3f} | {r.open_diff:+.3f} | {r.fill:.6f} | {r.fill_diff:+.6f} | {sources} |"
        )
    matched = np.isclose(samples.db_close, samples.em_close, rtol=0, atol=1e-6)
    em_count = samples.open_source.eq("东方财富日K").sum()
    lines += [
        "",
        f"以上交所或深交所公布的开盘价逐笔复核，与表中两家行情平台的日线均吻合。买入参考成交价等于外部开盘价乘 {1 + slip:.3f}，卖出乘 {1 - slip:.3f}，佣金单列。东财日 K 接口直接取得 {em_count}/{len(samples)} 笔开盘报价，集思录历史明细要求登录。",
        "",
        f"开盘价逐位相同的有 {samples.open_diff.eq(0).sum()}/{len(samples)} 笔。十笔库内开盘与收盘均复核到原始 Tushare 日线归档，模拟成交与库内开盘叠加约定滑点逐笔吻合。",
        "",
    ]
    for r in samples.loc[samples.open_diff.ne(0)].itertuples():
        lines.append(
            f"- {r.code} 于 {r.day} {'买入' if r.side == 'buy' else '卖出'} {r.quantity:g} 张。每张成交价差 {r.fill_diff:+.6f} 元，该笔成交额差 {r.gross_amount_diff:+.5f} 元（佣金前）。"
        )
    lines += [
        "",
        f"东财估值表的收盘价与腾讯和表内外部日线逐位相符，和库内收盘价逐位相同的有 {matched.sum()}/{len(samples)} 笔。下表列出差异。",
        "",
        "| 成交日 | 转债 | 库内收盘 | 东财收盘 | 收盘差（元/张） |",
        "|---|---|---:|---:|---:|",
    ]
    for r in samples.loc[~matched].itertuples():
        lines.append(
            f"| {r.day} | {r.code} | {r.db_close:.3f} | {r.em_close:.3f} | {r.close_diff:+.3f} |"
        )
    lines += [
        "",
        "有差异的开、收盘价与 Tushare 原始归档一致，三位小数的外部报价四舍五入到分后与对应归档价相同。上述成交额差按固定手数计算，全样本收益影响尚未测定。[逐笔数值、来源地址及归档请求编号](fills.csv)",
        "",
        "## A 的最大回撤与两个 B3 对照",
        "",
        f"A 从 {peak} 收盘高点跌至 {trough} 收盘低点，回撤 {-draw[trough]:.2%}。首次收复高点的日期为 {recovery[0] if len(recovery) else '开发期内未收复'}。三组使用相同交易日和费用口径。",
        "",
        "| 组合 | 起点资产（元） | 低点日资产（元） | 同期收益 | 区间内最大回撤 |",
        "|---|---:|---:|---:|---:|",
    ]
    holdings = []
    cash = {}
    labels = {"A": "A", "price": "B3 低价", "premium": "B3 低溢价"}
    for k, n in navs.items():
        assert n.index.equals(nav.index)
        assert np.allclose(n.cash_share, n.cash / n.nav)
        period = n.loc[peak:trough].nav
        lines.append(
            f"| {labels[k]} | {period.iloc[0]:,.2f} | {period.iloc[-1]:,.2f} | {period.iloc[-1] / period.iloc[0] - 1:+.2%} | {-(period / period.cummax() - 1).min():.2%} |"
        )
        cash[labels[k]] = n.groupby(n.index.str[:4]).cash_share.mean()
        h = pd.read_csv(dirs[k] / "holdings.csv")
        h = h[h.day.between(peak, trough)].copy()
        h["name"] = h.code.map(names)
        h["weight"] = h.value / h.day.map(n.nav)
        assert np.allclose(
            h.groupby("day").value.sum().reindex(period.index, fill_value=0)
            + n.loc[period.index].cash,
            period,
        )
        holdings.append(h.assign(portfolio=labels[k]))
    all_h = pd.concat(holdings)
    all_h.to_csv(OUT / "drawdown_holdings.csv", index=False, encoding="utf-8-sig")
    lines += [
        "",
        "A 在该区间收盘持有过的转债如下。天数仅计收盘仍持仓的交易日。[三个组合逐日逐券持仓、手数、市值和权重](drawdown_holdings.csv)",
        "",
        "| 代码 | 名称 | 首次持有 | 最后持有 | 持有天数 |",
        "|---|---|---|---|---:|",
    ]
    for code, group in holdings[0].groupby("code"):
        lines.append(
            f"| {code} | {group.name.iloc[0]} | {group.day.min()} | {group.day.max()} | {group.day.nunique()} |"
        )
    lines += [
        "",
        "## 分年度平均现金占比",
        "",
        "各交易日收盘现金除以当日总资产，再对当年交易日取等权平均。起始空仓日也参与计算。",
        "",
        "| 年份 | 交易日数 | A | B3 低价 | B3 低溢价 |",
        "|---|---:|---:|---:|---:|",
    ]
    for year, values in pd.DataFrame(cash).iterrows():
        lines.append(
            f"| {year} | {sum(nav.index.str.startswith(year))} | "
            + " | ".join(f"{v:.2%}" for v in values)
            + " |"
        )
    (OUT / "开发期核对.md").write_text("\n".join(lines) + "\n", encoding="utf8")


if __name__ == "__main__":
    main()
