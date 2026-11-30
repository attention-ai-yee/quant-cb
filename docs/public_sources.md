# 开发期公开数据核验

## v1 真实开发期口径

发行条款由 Tushare 与东方财富按证券核对。823 只券的赎回价格触发比例相符，其中 809 只使用 130%，10 只使用 120%，4 只使用 125%。两处转股起始自然日差异在开发期对应相同的首个可转股交易日或均在开发期结束后。[逐券条款](../reports/public_sources/v1_contract_check.csv)

停止交易日与无成交区间吻合的 93 段逐日标记。其余 65 段中，新浪日线核实 63 段无成交。参林转债和张行转债在 2019-07-24 有成交，分别用上交所和搜狐核对新浪的开高低收和成交量。成交额分别采用上交所原值和搜狐披露精度，再用独立日线的成交量、最高价和最低价检验单位。[逐日证据](../reports/public_sources/v1_sessions.csv)

原始 99 项失败请求是按月、按关键词的全市场查询。按调仓时已知的合格池缩小复查范围。个股公告索引也可能列出同一发行人的其他证券；实施决定入库需核对券名与发行人正文。[窗口清单](../reports/public_sources/v1_failed_windows.csv) · [涉及券和日期](../reports/public_sources/v1_targeted_retries.csv) · [调仓日池成员](../reports/public_sources/v1_window_pools.csv)

在已有基础档案上依次运行 `scripts/dev_contracts.py`、`scripts/akshare_history.py --gap-quotes`、`scripts/v1_sessions.py` 和 `scripts/v1_retry.py`。以 `--partial` 导入 `v1_retry_decisions.csv` 后，`quant-cb select --period dev` 执行审计和实资模式 A、B 比较。逐组合报告记录规则用量。日期延迟和结算估算见设计文档第 8.2 节。

## 原始台账核验记录（采用 v1 替代规则之前）

开发期从 2019-01-02 至 2023-12-29，行情回看从 2018-10-01 开始。按 v0.3 第 4 节公募、上市市场、券种和代码范围，共有 823 只转债。东方财富按券取得公告索引，巨潮按八类条件分别取得 108 个月的索引。每次下载校验分页总数。两个平台转载同一公告只证明公告身份和披露日相符。交易日、结算金额和停牌状态另按字段核验。

| 核查内容 | 开发期结果 |
|---|---|
| 公告身份 | 东方财富 7,870 条相关记录中，5,833 条能按证券、发行人、日期和标题与巨潮唯一配对。巨潮另有 383 条含转债字样的相关标题未配对。 |
| 退市日期 | 278 只退市券中，275 只的 Tushare 摘牌日与东方财富相符。济川、蓝盾、搜特另存发行人及公开披露证据。 |
| 最后成交日 | 275 只的 Tushare 最后正成交量日期与集思录日期相符。江南、辉丰、搜特的集思录日期分别对应停止交易、暂停上市和摘牌。 |
| 赎回字段 | 东方财富与新浪刊载的发行人公告中，197 只的价格、191 只的登记日取得一致记录。117 只券的执行日与公告所列投资者到账日或发放日不同。 |
| AKShare 补录后的台账 | 1,160 条赎回状态、292 条债券停复牌或停止交易记录、24 条终止记录。 |
| 回测门槛 | A1、A2、A3、A4、A6、A8 通过。A5 缺完整强赎状态历史，A7 缺完整停止交易公告覆盖。正式开发期回测入口在模拟成交前终止。 |

圆通转债 2019-07-24 的成交额由 3,768.5687 万元更正为 4,768.5687 万元，保留原始响应。搜狐显示 4,768.569 万元。2020-02-21 的强赎决定与 02-28 公布的结算细节分别入库，个人税后赎回价为 100.22 元。该券税前价格为 100.27 元。[上交所历史行情](https://yunhq.sse.com.cn:32042/v1/sh1/dayk/110046?select=date,open,high,low,close,volume,amount&begin=20190722&end=20190726) · [搜狐历史行情](https://q.stock.sohu.com/hisHq?code=cn_110046&start=20190722&end=20190726&stat=1&order=D&period=d&rt=json) · [发行人赎回公告全文](https://epaper.cs.com.cn/zgzqb/html/2020-02/28/nw.D110000zgzqb_20200228_4-B006.htm)

审计对策略券种使用原有阈值，保留原始全表异常行。全表 6 条成交均价异常来自定向券 TCL 定转 2，6,560 条溢价异常均在策略券种以外。票息抽样 20/20 通过。全部 1,421 个可比票息中，迪贝与法本仍有 0.004 元和 0.005 元的参考价差，保留在 `docs/data_audit.all-coupons.csv`。电气转债在 2020-01-31 公告调整付息安排后按 02-03 登记、02-04 支付。[上海电气公告](https://static.cninfo.com.cn/finalpage/2020-01-31/1207286839.PDF) · [上交所春节休市业务安排](https://www.sse.com.cn/aboutus/mediacenter/hotandd/c/c_20200202_4991648.shtml)

实测 AKShare 1.17.26。集思录强赎接口返回当前快照，东方财富转债资料接口可读取已退市券的赎回资料。通过两个入口访问同一供应商按一个来源计数。历史停牌查询曾返回超出指定日期的股票记录，未纳入债券停牌台账。[AKShare 债券接口](https://akshare.akfamily.xyz/data/bond/bond.html)

## 复现

### AKShare 增量

本次从 AKShare 的巨潮历史披露接口、东方财富个股公告和转债重要日期接口，以及新浪转债资料和日线接口取数。278 只退市券中，275 只的停止交易日与 Tushare 行情一致，276 只的摘牌日与 Tushare 基础资料一致。巨潮与东方财富均转载同一发行人公告时，核对的是公告身份、日期和明示状态。两处转载不构成两份独立的董事会决定。

按公告自然键去重后，新增 888 条赎回状态，其中强赎风险提示 393 条、不强赎 456 条、实施强赎 19 条、到期赎回 20 条。另补充一条原有记录的字段。新增 11 条停止交易、24 条复牌和 20 条终止记录。程序以巨潮披露时间处理本批带时分的公告。同和转债在 2022-01-12 07:40 提示可能满足赎回条件，18:32 公告不强赎，后者从 01-13 的收盘信号起生效。

分月按四个关键词查询时，252 个查询窗口中有 99 个未成功取得结果。另用 AKShare 1.20.70 的东方财富个股公告接口完成 384 个定向查询。两轮核验均以部分记录导入。输出目录 `reports/public_sources/` 中的 `akshare_cb_call.csv`、`akshare_bond_halt.csv`、`akshare_terminal.csv` 包含逐条证据。`akshare_dates.csv` 和 `akshare_cash_checks.csv` 保留日期及结算字段对照。

以下命令在已有基础核验文件的仓库根目录运行。个股公告接口需要 AKShare 1.20.70 或支持该接口的后续版本。

```powershell
.venv/Scripts/python scripts/akshare_history.py
.venv/Scripts/python scripts/akshare_history.py --issuer-only
.venv/Scripts/python scripts/akshare_fill.py
foreach ($kind in @('cb_call','bond_halt','terminal')) {
    .venv/Scripts/quant-cb data import-announcements $kind "reports/public_sources/akshare_$kind.csv" --since 2018-10-01 --until 2023-12-29 --source "AKShare 历史字段及双源逐条核验" --partial
    if ($LASTEXITCODE -ne 0) { throw "AKShare 补录失败" }
}
.venv/Scripts/quant-cb data audit
```

### 基础核验文件

已有基础批次和 AKShare 批次后，可以离线定位影响开发期的具体券和日期。运行 `scripts/event_gaps.py` 会重建四个文件。执行以下命令可导入两张补充台账并刷新核对结果。

```powershell
.venv/Scripts/python scripts/event_gaps.py
if ($LASTEXITCODE -ne 0) { throw "核对失败" }
.venv/Scripts/quant-cb data import-announcements cb_call reports/public_sources/verified_call_decisions.csv --since 2018-10-01 --until 2023-12-29 --source "发行人实施公告与双平台发布日期、集思录退出原因核对" --partial
if ($LASTEXITCODE -ne 0) { throw "强赎补录失败" }
.venv/Scripts/quant-cb data import-announcements bond_halt reports/public_sources/verified_close_stops.csv --since 2018-10-01 --until 2023-12-29 --source "发行人收市后停止交易，AKShare 东财停止日和交易日历核验" --partial
if ($LASTEXITCODE -ne 0) { throw "停止交易补录失败" }
.venv/Scripts/python scripts/event_gaps.py
.venv/Scripts/quant-cb data audit
```

`reports/public_sources/call_review.csv` 逐券列出强赎和到期退出的最后成交日、台账中首个已知实施状态、截至摘牌是否有结算日和税后价。`halt_review.csv` 逐段列出行情空档、起点是否有正式台账，以及是否与 AKShare 的退出停止日吻合。后者只核实生效边界，单凭该字段无法确认何时已向市场披露。

### 基础档案重建

在仓库根目录安装 `.[public-data]` 后运行。原始公告索引和正文查询缓存在 `data/public_notices/`，核验明细在 `reports/public_sources/`。强赎预警、首次实施公告、税后结算，以及停复牌生效日仍需逐字段核对。区间内观测到零成交仅用于定位待查日期。

```powershell
.venv/Scripts/python scripts/structured_bonds.py
.venv/Scripts/python scripts/public_notices.py bond_category redemption stop_trading suspend_cb suspend_convertible resume_cb delist_cb delist_convertible
.venv/Scripts/python scripts/reconcile_notices.py
.venv/Scripts/python scripts/redemption_terms.py
.venv/Scripts/python scripts/halt_evidence.py
.venv/Scripts/python scripts/reconcile_notices.py
foreach ($kind in @('cb_call','terminal','bond_halt')) {
    .venv/Scripts/quant-cb data import-announcements $kind "reports/public_sources/partial_$kind.csv" --since 2015-01-13 --until 2023-12-29 --source "公开披露逐条对照" --partial
    if ($LASTEXITCODE -ne 0) { throw "公告导入失败" }
}
.venv/Scripts/quant-cb data audit
```
