# Tushare 接口实测

日期参数限定在开发期。基础资料接口可能返回当前修订值。样例不作为历史决策输入。

## cb_basic

请求参数 `{'ts_code': '113011.SH'}`
返回 1 行（请求最多两行），字段：

ts_code, bond_full_name, bond_short_name, cb_type, stk_code, list_date, delist_date, exchange, value_date, maturity_date, issue_size, issue_rating, first_conv_price, rate_clause

```json
[["113011.SH", "中国光大银行股份有限公司公开发行可转换公司债券", "光大转债", "CB", "601818.SH", "20170405", "20230317", "SH", "20170317", "20230317", 30000000000.0, "AAA", 4.36, "20170317-20180316,票面利率:0.20%;20180317-20190316,票面利率:0.50%;20190317-20200316,票面利率:1.00%;20200317-20210316,票面利率:1.50%;20210317-20220316,票面利率:1.80%;20220317-20230316,票面利率:2.00%"]]
```

## cb_daily

请求参数 `{'trade_date': '20221229', 'ts_code': '113011.SH'}`
返回 1 行（请求最多两行），字段：

ts_code, trade_date, pre_close, open, high, low, close, vol, amount, bond_value, bond_over_rate, cb_value, cb_over_rate

```json
[["113011.SH", "20221229", 104.45, 104.46, 104.53, 104.39, 104.49, 84263.0, 8800.9043, 104.4, 0.08, 90.75, 15.14]]
```

## cb_call

请求参数 `{'ts_code': '113011.SH', 'end_date': '20231229'}`
请求失败：抱歉，您没有接口(cb_call)访问权限，权限的具体详情访问：https://tushare.pro/document/1?doc_id=108。

## cb_rating

请求参数 `{'ts_code': '113011.SH', 'end_date': '20231229'}`
返回 2 行（请求最多两行），字段：

ts_code, ann_date, rating_date, rating_com_name, rating_way, rating_type, rating, rating_outlook

```json
[["113011.SH", "20220525", "20220523", "中诚信国际信用评级有限责任公司", "跟踪评级", "长期", "AAA", null]]
```

## cb_share

请求参数 `{'ts_code': '113011.SH', 'end_date': '20231229'}`
返回 2 行（请求最多两行），字段：

ts_code, bond_short_name, publish_date, end_date, issue_size, convert_price_initial, convert_price, convert_val, convert_vol, convert_ratio, acc_convert_val, acc_convert_vol, acc_convert_ratio, remain_size, total_shares

```json
[["113011.SH", "光大转债", "20230318", "20230316", 30000000000.0, 4.26, 3.35, 16927011188.6, 5052839086.0, 56.423371, 22730795000.0, 6596456061.0, 75.7693, 7269205000.0, 59085551061.0]]
```

## cb_rate

请求参数 `{'ts_code': '113011.SH'}`
请求失败：抱歉，您没有接口(cb_rate)访问权限，权限的具体详情访问：https://tushare.pro/document/1?doc_id=108。

## cb_price_chg

请求参数 `{'ts_code': '113011.SH', 'end_date': '20231229'}`
请求失败：抱歉，您没有接口(cb_price_chg)访问权限，权限的具体详情访问：https://tushare.pro/document/1?doc_id=108。

## trade_cal

请求参数 `{'exchange': 'SSE', 'start_date': '20231225', 'end_date': '20231229'}`
返回 2 行（请求最多两行），字段：

exchange, cal_date, is_open, pretrade_date

```json
[["SSE", "20231229", 1, "20231228"]]
```

## daily

请求参数 `{'ts_code': '601818.SH', 'trade_date': '20231229'}`
返回 1 行（请求最多两行），字段：

ts_code, trade_date, open, high, low, close, pre_close, change, pct_chg, vol, amount

```json
[["601818.SH", "20231229", 2.9, 2.91, 2.89, 2.9, 2.9, 0.0, 0.0, 924184.57, 268430.865]]
```

## adj_factor

请求参数 `{'ts_code': '601818.SH', 'trade_date': '20231229'}`
返回 1 行（请求最多两行），字段：

ts_code, trade_date, adj_factor

```json
[["601818.SH", "20231229", 1.8232]]
```

## namechange

请求参数 `{'ts_code': '601818.SH', 'end_date': '20231229'}`
返回 1 行（请求最多两行），字段：

ts_code, name, start_date, end_date, ann_date, change_reason

```json
[["601818.SH", "光大银行", "20100818", null, "20100818", "其他"]]
```

## suspend_d

请求参数 `{'trade_date': '20231229'}`
返回 2 行（请求最多两行），字段：

ts_code, trade_date, suspend_timing, suspend_type

```json
[["002021.SZ", "20231229", null, "R"]]
```

## index_daily

请求参数 `{'ts_code': '000832.CSI', 'trade_date': '20231229'}`
返回 1 行（请求最多两行），字段：

ts_code, trade_date, close, open, high, low, pre_close, change, pct_chg, vol, amount

```json
[["000832.CSI", "20231229", 390.7942, 388.6228, 391.3148, 388.6228, 388.5673, 2.2269, 0.5731, 35981.68, 49884463.2]]
```

## index_basic

请求参数 `{'market': 'CSI', 'ts_code': '000985.CSI'}`
返回 1 行（请求最多两行），字段：

ts_code, name, market, publisher, category, base_date, base_point, list_date

```json
[["000985.CSI", "中证全指", "CSI", "中证指数有限公司", "规模指数", "20041231", 1000.0, "20110802"]]
```

## index_member_all

请求参数 `{'ts_code': '601818.SH', 'is_new': 'Y'}`
返回 1 行（请求最多两行），字段：

l1_code, l1_name, l2_code, l2_name, l3_code, l3_name, ts_code, name, in_date, out_date, is_new

```json
[["801780.SI", "银行", "801783.SI", "股份制银行Ⅱ", "857831.SI", "股份制银行Ⅲ", "601818.SH", "光大银行", "20100805", null, "Y"]]
```

## 单位核验

cb_daily 的 vol 为手，amount 为万元，cb_over_rate 为百分点。样例成交均价可以用 amount × 10000 ÷ (vol × 10) 与当日高低价核对。
cb_share 的 remain_size 按面值元保存，进入策略前除以一亿。正股日线 close 使用未复权价。
cb_call 权限不足时使用逐公告日期的完整历史台账。cb_rate 可用发行条款推算后核对实际付息公告；cb_price_chg 可由当日 cb_value 和未复权正股收盘反推。

[Tushare 转债行情](https://tushare.pro/document/2?doc_id=187) · [Tushare 赎回信息](https://tushare.pro/document/2?doc_id=269)
