# 可转债量化 · quant-cb

基于[设计文档 v0.3](可转债量化_设计文档_v0.3.md)的 Python 开发期研究程序。输入是带公告日期的沪深转债资料、交易日历和日行情。输出是每日净值、逐笔成交、逐券过滤原因、风险事件、风险暴露和开发期比较报告。

首次使用请看 [Windows 使用指南](docs/使用指南.md)，可直接打开已归档的报告，也可用本地快照重跑开发期。

**当前阶段**　v1 已完成一次正式留出期验证，结果未通过。独立的前向模拟已签署，2026 年 12 月 4 日首次形成信号，12 月 7 日首次模拟成交。C1、C1-W、C2 和 C3 各用 2 万、4 万元两档模拟本金，另记 B1、B2 和 4,000 组随机对照。当前没有实盘交易。

[服务器运行与恢复](server/README.md) · [v1 留出期报告](runs/holdout-v1/report.md) · [第二阶段预注册](docs/forward/prereg-forward-v1.md) · [查看前向月报和任务日志](docs/使用指南.md#第二阶段前向模拟)

[模拟账户归因示例](docs/research/2026-12-forward-attribution.md) · [归因口径和下一轮独立研究](docs/research/forward-study.md) · [执行与数据核验记录](docs/forward/integrity-2026-12.md)

[查看私人看板、每日成交明细与备用行情口径](docs/forward/board-and-reserve.md)

## 在 Windows 上运行

在仓库根目录使用 Python 3.11 或更高版本。首次安装后，离线演示和测试都可以断网运行。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev,forward]"
.\.venv\Scripts\quant-cb.exe demo
.\.venv\Scripts\quant-cb.exe demo --full
.\.venv\Scripts\python.exe -m pytest -q
```

`demo` 在临时数据库中构造 22 只虚构转债，通过与真实数据相同的时点关联、选券和成交引擎生成报告。`--full` 还会运行 D0、开发期对照组、成本压力和九组敏感性检验。输出位于 `runs/demo/`，报告会明确标注样本来源。合成样本的收益率仅用于验证账务和程序行为。

## 同步和核查真实数据

Tushare 凭据依次读取环境变量 `TUSHARE_TOKEN`、仓库根目录的 `.env` 和本机 Tushare SDK 的凭据。配置样例见 [.env.example](.env.example)。数据缓存目录和凭据均已加入 Git 忽略规则。

```powershell
.\.venv\Scripts\quant-cb.exe data probe
.\.venv\Scripts\quant-cb.exe data sync --since 2018-10-01 --until 2023-12-29
.\.venv\Scripts\quant-cb.exe data audit
.\.venv\Scripts\quant-cb.exe universe --date 2023-12-29 --output reports/universe_20231229.csv
```

- 接口探查结果在 [docs/api_samples.md](docs/api_samples.md)。当前凭据能查询转债日线、评级、转股和余额历史、正股、行业、指数与日历。实测赎回、票息和转股价调整三个专门接口返回无权限。
- 同步把请求参数、拉取时间和原始响应保存在 `data/raw/`，规范化历史表在 `data/quant_cb.duckdb`。重跑相同命令会跳过已完成的请求。`--refresh` 用于重新拉取修订数据。同步会先保存可取得的数据，再汇总权限缺口并返回非零退出码。
- 行情按交易日获取，转债成交量为手，成交额为万元。历史余额取公告中的面值元并换算为亿元。正股价格取当日未复权收盘。历史转股价调整接口缺失时，输出用当日转股价值反推的转股价。
- `universe` 与回测共用收盘信号。F11 按转股期内的行情触发并限制新买和加仓，实际强赎决定另触发事件卖单。日期型公告的延迟使用 `announcement_lag_days`。缺少条款、历史名称、评级、余额或报价的券列出相应原因。
- `data audit` 生成 `docs/data_audit.md` 及覆盖曲线、溢价和价格异常明细。正式回测会对当前快照重新执行审计。开发阶段用开发期退市券和赎回公告进行核验，文档指定的 2024、2026 年案例留待之后的独立验证。

## 补录公告台账

开发期历史公告和关键字段的核验结果见[公开数据核验记录](docs/public_sources.md)。已核实的部分记录可通过 `--partial` 导入，每行须含 `source_url` 和 `second_url`。部分记录只用于对应证券和日期。债券全天停复牌的台账名为 `bond_halt`，列为 `ts_code,ann_date,event_date,action`。其中 `suspend`、`resume` 和 `stop` 分别表示暂停交易、恢复交易和停止交易。

`data import-announcements` 接受由交易所或发行人公告核对过的 CSV。`--since` 和 `--until` 声明**按公告日完整覆盖的全市场区间**。同类资料在覆盖区间内重新导入时，以新文件为准。请使用 `YYYY-MM-DD` 或 `YYYYMMDD` 日期，代码保留交易所后缀，`--source` 记录原始出处。

| 台账 | CSV 必需列 | 口径 |
|---|---|---|
| `cb_call` | `ts_code,ann_date,is_call,call_date,call_price_tax` | 保留提示、满足、实施、到期和不强赎的历史转换。赎回价为税后元/张。尚未确定的结算日、价格留空。 |
| `coupon` | `ts_code,ann_date,record_date,pay_date,gross` | 登记日和支付日取实际公告，gross 为元/张的税前利息。仅录独立支付的利息，已包含在最终赎回款里的利息不能重复列入。 |
| `terminal` | `ts_code,ann_date,event_date,kind` | 停止交易或终止上市公告。kind 取 `default`、`redemption` 或 `delisting`。赎回金额取对应的 cb_call 记录。 |

```powershell
.\.venv\Scripts\quant-cb.exe data coupon-schedule --output data/coupon_candidates.csv
.\.venv\Scripts\quant-cb.exe data import-announcements cb_call data/verified_calls.csv --since 2018-10-01 --until 2023-12-29 --source "核验过的公告档案及版本"
```

没有导入付息台账时，程序根据发行票息条款和交易日历计算付息日与登记日。A6 按时间等距抽取 20 次付息，比对登记日收盘价与除息参考价，保存每个样本。条款覆盖不足或样本核验失败时，可以用发行人公告校正并导入完整台账。

## 开发期回测

```powershell
.\.venv\Scripts\quant-cb.exe backtest --period dev --mode real --score A
.\.venv\Scripts\quant-cb.exe backtest --period dev --mode frictionless --score B
.\.venv\Scripts\quant-cb.exe select --period dev
.\.venv\Scripts\quant-cb.exe sensitivity --period dev
.\.venv\Scripts\quant-cb.exe report --run <run_id>
```

- 本金 2 万元、每手 10 张。实资佣金按沪市万二、深市千一计算，每笔最低 1 元。D0 入选候选 A 已记入[预注册草案](docs/preregistration.md)。
- 收盘生成目标，次日开盘先卖后买。常规退出服从周调仓与排名缓冲。E1–E6 每日检查，事件卖单持续到成交或终止结算。跌停卖单、涨停买单和停牌单顺延，未卖掉的持仓继续占用行业、发行人和仓位名额。
- real 模式按整手、滑点和最低佣金记账。frictionless 用可分割的等权组合和零成本。B2 为带成本的合格池可分割等权组合。D0 仅以默认参数 real 模式比较 A/B。D1–D7、压力测试和 S1–S9 只评价选中的候选。
- 每个运行目录含 `report.md`、净值图、`nav.csv`、`trades.csv`、`orders.csv`、`events.csv`、`holdings.csv`、`cashflows.csv`、`universe.csv`、`universe_stats.csv`、`metrics.json`、`config.yaml` 和 `meta.json`，以及行业、信用、剩余期限和退出后价格诊断。净值是含现金和已到账利息的人民币资产额，最大回撤指标按损失幅度报告。批量比较另写 `development-*.md/json`，每个组合都可追溯到独立的运行目录。
- 数据哈希按规范化数据与主键顺序计算，排除拉取时间。运行登记使用 `runs/registry.sqlite`。无 Git 提交时，元数据记为 `uncommitted` 并保存实际源码哈希。

## v1 历史验证

开发窗口为 2019-01-02 至 2023-12-29，2018-10-01 起的数据用于回看。开发期回测入口会先执行数据审计。[开发期副本演练](docs/presign/holdout_rehearsal.md)、[正式验证](runs/holdout-v1/report.md)和[留出期复盘](docs/postmortems/2026-12-v1-holdout.md)保留了各阶段的记录。
