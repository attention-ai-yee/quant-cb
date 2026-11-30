"""A small deterministic, wholly fictional market for offline end-to-end testing."""

from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from .pit import build
from .store import Store


def demo_market(cfg):
    with TemporaryDirectory() as folder:
        store = Store(folder)
        days = pd.bdate_range("2018-10-01", "2019-02-15")
        dates = days.strftime("%Y%m%d").tolist()
        codes = [f"110{i:03d}.SH" for i in range(1, 23)]
        stocks = [f"600{i:03d}.SH" for i in range(len(codes))]

        def put(api, rows):
            store.put(
                api,
                pd.DataFrame(rows),
                {"source": "fictional", "start_date": dates[0], "end_date": dates[-1]},
                "",
                dates[-1],
            )

        put("trade_cal", [{"cal_date": d, "is_open": "1"} for d in dates])
        basic = []
        bars = []
        names = []
        industries = []
        stocks_daily = []
        balances = []
        for i, (code, issuer) in enumerate(zip(codes, stocks)):
            basic.append(
                {
                    "ts_code": code,
                    "stk_code": issuer,
                    "bond_short_name": f"样券{i + 1:02}",
                    "bond_full_name": f"公开发行可转换公司债券样券{i + 1:02}",
                    "cb_type": "CB",
                    "exchange": "SH",
                    "list_date": dates[0],
                    "delist_date": "20190129" if i == 0 else None,
                    "value_date": dates[0],
                    "maturity_date": "20241001",
                    "issue_rating": "AA",
                    "issue_size": 300000000.0,
                    "rate_clause": "",
                }
            )
            balances.append(
                {
                    "ts_code": code,
                    "publish_date": dates[0],
                    "end_date": dates[0],
                    "remain_size": 300000000.0 + i * 1000000,
                }
            )
            names.append(
                {
                    "ts_code": issuer,
                    "name": f"样股{i + 1}",
                    "start_date": dates[0],
                    "end_date": None,
                    "ann_date": dates[0],
                }
            )
            industries.append(
                {
                    "ts_code": issuer,
                    "l3_code": str(i % 7),
                    "l1_name": f"行业{i % 7}",
                    "in_date": dates[0],
                    "out_date": None,
                }
            )
            for j, d in enumerate(dates):
                value = 98 + i * 0.6 + j * 0.015
                close = value - 0.014
                parity = 95.0 if i < 7 else 80.0 + (i * 7) % 12
                if i == 1 and "20181225" <= d <= "20190122":
                    parity = 135
                vol = 8500.0
                if i == 0 and d in {"20190125", "20190128", "20190129"}:
                    vol = 0.0
                bars.append(
                    {
                        "ts_code": code,
                        "trade_date": d,
                        "open": value - 0.022,
                        "high": value + 0.2,
                        "low": value - 0.2,
                        "close": close,
                        "pre_close": value - 0.029,
                        "vol": vol,
                        "amount": vol * 10 * close / 10000,
                        "cb_value": parity,
                        "cb_over_rate": (close / parity - 1) * 100,
                    }
                )
                stocks_daily.append(
                    {
                        "ts_code": issuer,
                        "trade_date": d,
                        "close": 8.0 + i * 0.01,
                        "vol": 10000.0,
                    }
                )
        put("cb_basic", basic)
        put(
            "cb_contract",
            [
                {
                    "ts_code": code,
                    "list_date": dates[0],
                    "conv_start_date": dates[0],
                    "conv_end_date": "20241001",
                    "par": 100,
                    "call_clause": "收盘价不低于当期转股价格的130%",
                }
                for code in codes
            ],
        )
        put("cb_daily", bars)
        put("daily", stocks_daily)
        put("cb_share", balances)
        put("namechange", names)
        put("index_member_all", industries)
        put(
            "cb_rating",
            [
                {
                    "ts_code": codes[3],
                    "ann_date": "20190115",
                    "rating_date": "20190115",
                    "rating_com_name": "样例",
                    "rating_type": "长期",
                    "rating": "A",
                }
            ],
        )
        put(
            "cb_call",
            [
                {
                    "ts_code": codes[0],
                    "ann_date": "20190124",
                    "is_call": "公告实施强赎",
                    "call_date": "20190129",
                    "call_price_tax": 101.0,
                },
                {
                    "ts_code": codes[1],
                    "ann_date": "20190114",
                    "is_call": "公告提示强赎",
                    "call_date": None,
                    "call_price_tax": None,
                },
                {
                    "ts_code": codes[1],
                    "ann_date": "20190122",
                    "is_call": "公告不强赎",
                    "call_date": None,
                    "call_price_tax": None,
                },
            ],
        )
        put(
            "coupon",
            [
                {
                    "ts_code": codes[2],
                    "ann_date": "20190108",
                    "record_date": "20190114",
                    "pay_date": "20190115",
                    "gross": 2.0,
                }
            ],
        )
        put(
            "index_daily",
            [
                {
                    "ts_code": t,
                    "trade_date": d,
                    "close": 1000 + j * 0.1 + np.sin(j) * 0.2,
                }
                for t in ["000832.CSI", "000985.CSI"]
                for j, d in enumerate(dates)
            ],
        )
        market = build(store, cfg, days[-1].date())
        store.db.close()
    market.source = "合成样本（仅供功能验证）"
    return market
