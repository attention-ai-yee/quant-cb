"""Tushare HTTPS transport, pagination and endpoint discovery."""

import os
import time
from pathlib import Path

import pandas as pd
import requests
from dotenv import dotenv_values


def credentials():
    key = os.environ.get("TUSHARE_TOKEN") or dotenv_values(".env").get("TUSHARE_TOKEN")
    if not key:
        import tushare

        key = tushare.get_token()
    if not key:
        raise ValueError("请在 .env 设置 TUSHARE_TOKEN")
    return key


class Client:
    def __init__(self):
        self.token = credentials()
        self.session = requests.Session()

    def request(self, api, params, fields=""):
        for attempt in range(3):
            try:
                r = self.session.post(
                    "https://api.tushare.pro",
                    json={
                        "api_name": api,
                        "token": self.token,
                        "params": params,
                        "fields": fields,
                    },
                    timeout=30,
                )
                r.raise_for_status()
                obj = r.json()
                if obj["code"] and attempt < 2 and "每分钟" in str(obj.get("msg")):
                    time.sleep(61)
                    continue
                if obj["code"]:
                    raise ValueError(
                        str(obj.get("msg")).replace(self.token, "[redacted]")
                    )
                return obj["data"]
            except (requests.ConnectionError, requests.Timeout):
                if attempt == 2:
                    raise
                time.sleep(2**attempt)

    def frame(self, api, params, fields=""):
        parts = []
        offset = 0
        while True:
            page = self.request(api, {**params, "offset": offset}, fields)
            rows = page["items"]
            parts.append(pd.DataFrame(rows, columns=page["fields"]))
            if not page.get("has_more"):
                break
            if not rows:
                raise ValueError(f"{api} returned empty intermediate page")
            offset += len(rows)
        return pd.concat(parts, ignore_index=True)


BOND_FIELDS = "ts_code,trade_date,pre_close,open,high,low,close,vol,amount,bond_value,bond_over_rate,cb_value,cb_over_rate"
PROBES = {
    "cb_basic": (
        {"ts_code": "113011.SH"},
        "ts_code,bond_full_name,bond_short_name,cb_type,stk_code,list_date,delist_date,exchange,value_date,maturity_date,issue_size,issue_rating,first_conv_price,rate_clause",
    ),
    "cb_daily": ({"trade_date": "20221229", "ts_code": "113011.SH"}, BOND_FIELDS),
    "cb_call": ({"ts_code": "113011.SH", "end_date": "20231229"}, ""),
    "cb_rating": ({"ts_code": "113011.SH", "end_date": "20231229"}, ""),
    "cb_share": ({"ts_code": "113011.SH", "end_date": "20231229"}, ""),
    "cb_rate": ({"ts_code": "113011.SH"}, ""),
    "cb_price_chg": ({"ts_code": "113011.SH", "end_date": "20231229"}, ""),
    "trade_cal": (
        {"exchange": "SSE", "start_date": "20231225", "end_date": "20231229"},
        "",
    ),
    "daily": ({"ts_code": "601818.SH", "trade_date": "20231229"}, ""),
    "adj_factor": ({"ts_code": "601818.SH", "trade_date": "20231229"}, ""),
    "namechange": ({"ts_code": "601818.SH", "end_date": "20231229"}, ""),
    "suspend_d": ({"trade_date": "20231229"}, ""),
    "index_daily": ({"ts_code": "000832.CSI", "trade_date": "20231229"}, ""),
    "index_basic": ({"market": "CSI", "ts_code": "000985.CSI"}, ""),
    "index_member_all": ({"ts_code": "601818.SH", "is_new": "Y"}, ""),
}


def probe(path=Path("docs/api_samples.md")):
    import json

    client = Client()
    lines = [
        "# Tushare 接口实测",
        "",
        "日期参数限定在开发期。基础资料接口可能返回当前修订值。样例不作为历史决策输入。",
    ]
    for api, (params, fields) in PROBES.items():
        lines.extend(["", f"## {api}", "", f"请求参数 `{params}`"])
        try:
            page = client.request(api, {**params, "limit": 2}, fields)
        except (ValueError, requests.RequestException) as exc:
            lines.append(f"请求失败：{exc}")
            continue
        lines += [
            f"返回 {len(page['items'])} 行（请求最多两行），字段：",
            "",
            ", ".join(page["fields"]),
            "",
            "```json",
            json.dumps(page["items"][:1], ensure_ascii=False),
            "```",
        ]
    lines.extend(
        [
            "",
            "## 单位核验",
            "",
            "cb_daily 的 vol 为手，amount 为万元，cb_over_rate 为百分点。样例成交均价可以用 amount × 10000 ÷ (vol × 10) 与当日高低价核对。",
            "cb_share 的 remain_size 按面值元保存，进入策略前除以一亿。正股日线 close 使用未复权价。",
            "cb_call 权限不足时使用逐公告日期的完整历史台账。cb_rate 可用发行条款推算后核对实际付息公告；cb_price_chg 可由当日 cb_value 和未复权正股收盘反推。",
            "",
            "[Tushare 转债行情](https://tushare.pro/document/2?doc_id=187) · [Tushare 赎回信息](https://tushare.pro/document/2?doc_id=269)",
        ]
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf8")
