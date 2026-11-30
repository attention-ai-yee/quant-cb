# 独立数据审计 A1–A8

区间 20240102 至 20261127。
核验后行情 314,284 行，有成交 311,976 行。

| 检查 | 结果 | 证据 |
|---|---|---|
| A1 | PASS | 策略券种成交均价超限 0 / 310864，全表 1 / 311976 |
| A2 | PASS | 交易日 703，整日无成交数据 0，双指数覆盖 True，成交券数最大单日降幅 20260727 -0.97%。 2024-06-24 全表成交 533 只，设计文档参考 533 只。 |
| A3 | PASS | 区间内退市且保留行情 389 只，缺基础信息 0 只；广汇转债 2024-06-21 收盘 57.542 元，设计文档参考 57.54 元 |
| A4 | PASS | 策略券种溢价率超限 22 / 310864，全表 167 / 311967，全表缺少对照 9 |
| A5 | PASS | 发行条款及转股期覆盖 705/705 只，实施与不强赎按披露入账，缺失预警按行情计算。已知结算日且公告早于最后成交日 167 条，同日决定冲突 0 组，未映射状态 []。实施披露/最后成交 盈峰转债 20260506/20260525，富春转债 20260430/20260525，银微转债 20260702/20260721 |
| A6 | PASS | 发行条款推算，资料覆盖 True，预先等距抽样 20 次，除息参考价吻合 20 次，要求 20 次 |
| A7 | PASS | 缺表 []，未覆盖的正股/评级查询 0/0，策略券种成交行非正价格 0，无成交且无停牌记录或双源证据的券日 0。 |
| A8 | PASS | 9e0bcf14739adf9b7bc617bb795a72e4357454f4a09a72faab650e2797eb2e1a |

A1–A7 检查新增区间。A8 对独立库中截至截止日的全部规范化数据、覆盖记录和适用票息修订计算 SHA-256，包含开发期历史。[逐表行数和日期范围](window_audit.inventory.csv)。A8 记录版本，数据缺口按相应检查项披露。

[A1 和 A4 逐项复核](presign/window_quote_exceptions.md) · [A5 公告与条款核验](presign/window_events.md) · [A7 缺行情和停牌核验](presign/window_gap_summary.md)

## 行情覆盖

![每日数量](window_audit.coverage.png)

各项明细与本报告同目录，文件后缀分别为 .units.csv（成交单位）、.premium.csv（溢价差异）、.prices.csv（异常价格）、.coupons.csv（除息抽样）。

## 字段缺失率

```json
{
  "adj_factor": {
    "ts_code": 0.0,
    "trade_date": 0.0,
    "adj_factor": 0.0,
    "available_date": 0.0
  },
  "bond_halt": {
    "ts_code": 0.0,
    "ann_date": 0.0,
    "event_date": 0.0,
    "action": 0.0,
    "available_date": 0.0
  },
  "cb_basic": {
    "ts_code": 0.0,
    "bond_full_name": 0.0,
    "bond_short_name": 0.0,
    "cb_type": 0.0,
    "stk_code": 0.0026,
    "list_date": 0.0,
    "delist_date": 0.2742,
    "exchange": 0.0,
    "value_date": 0.0,
    "maturity_date": 0.0,
    "issue_size": 0.0,
    "issue_rating": 0.0363,
    "first_conv_price": 0.0009,
    "rate_clause": 0.0009,
    "available_date": 0.0
  },
  "cb_call": {
    "ts_code": 0.0,
    "ann_date": 0.0,
    "is_call": 0.0,
    "call_date": 0.8218,
    "call_price_tax": 0.9809,
    "available_date": 0.0
  },
  "cb_daily": {
    "ts_code": 0.0,
    "trade_date": 0.0,
    "pre_close": 0.0,
    "open": 0.0,
    "high": 0.0,
    "low": 0.0,
    "close": 0.0,
    "vol": 0.0,
    "amount": 0.0,
    "bond_value": 0.0012,
    "bond_over_rate": 0.0012,
    "cb_value": 0.0012,
    "cb_over_rate": 0.0012,
    "available_date": 0.0
  },
  "cb_rating": {
    "ts_code": 0.0,
    "ann_date": 0.0,
    "rating_date": 0.0,
    "rating_com_name": 0.0,
    "rating_way": 0.0,
    "rating_type": 0.0,
    "rating": 0.0,
    "rating_outlook": 0.9085,
    "available_date": 0.0
  },
  "cb_share": {
    "ts_code": 0.0,
    "bond_short_name": 0.0,
    "publish_date": 0.0,
    "end_date": 0.0,
    "issue_size": 0.0,
    "convert_price_initial": 0.0,
    "convert_price": 0.0,
    "convert_val": 0.0002,
    "convert_vol": 0.0002,
    "convert_ratio": 0.0002,
    "acc_convert_val": 0.0,
    "acc_convert_vol": 0.0,
    "acc_convert_ratio": 0.0,
    "remain_size": 0.0,
    "total_shares": 0.0089,
    "available_date": 0.0
  },
  "daily": {
    "ts_code": 0.0,
    "trade_date": 0.0,
    "close": 0.0,
    "vol": 0.0,
    "available_date": 0.0
  },
  "index_daily": {
    "ts_code": 0.0,
    "trade_date": 0.0,
    "close": 0.0,
    "open": 0.0,
    "high": 0.0,
    "low": 0.0,
    "pre_close": 0.0,
    "change": 0.0,
    "pct_chg": 0.0,
    "vol": 0.0,
    "amount": 0.0,
    "available_date": 0.0
  },
  "index_member_all": {
    "l1_code": 0.0,
    "l1_name": 0.0,
    "l2_code": 0.0,
    "l2_name": 0.0,
    "l3_code": 0.0,
    "l3_name": 0.0,
    "ts_code": 0.0,
    "name": 0.0,
    "in_date": 0.0,
    "out_date": 0.7462,
    "is_new": 0.0,
    "available_date": 0.0
  },
  "namechange": {
    "ts_code": 0.0,
    "name": 0.0,
    "start_date": 0.0,
    "end_date": 0.416,
    "ann_date": 0.0,
    "change_reason": 0.0,
    "available_date": 0.0
  },
  "suspend_d": {
    "ts_code": 0.0,
    "trade_date": 0.0,
    "suspend_timing": 0.9878,
    "suspend_type": 0.0,
    "available_date": 0.0
  },
  "terminal": {
    "ts_code": 0.0,
    "ann_date": 0.0,
    "event_date": 0.0,
    "kind": 0.0,
    "available_date": 0.0
  },
  "trade_cal": {
    "exchange": 0.0,
    "cal_date": 0.0,
    "is_open": 0.0,
    "pretrade_date": 0.0,
    "available_date": 0.0
  }
}
```
