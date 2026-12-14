# 生产运维

阿里云使用仓库的 `ops/systemd` 基础单元和 `server/systemd` 运维配置。服务器须已有 `quant-cb` 运行用户、虚拟环境、冻结的数据快照、签署回执和原有运行状态。Tushare、飞书及发布凭据由服务器保管。更新前向执行代码时同步执行 [签署后的更正流程](../docs/forward/corrections.md)。预防性执行修复使用 `--require-identical-ledgers`，程序在切换前逐文件核对所有重算交易日的 CSV。

```sh
cd /opt/quant-cb/project
git pull --ff-only
sudo bash server/install.sh
sudo bash server/install.sh --check
systemctl list-timers --all 'quant-cb*'
```

对每只当日有成交的转债，四项估值全部为有限数值后才封存。有挂单的前一日账本若在本日 09:30 或之后才封存，所有模拟账户跳过该开盘，并沿用原有的挂单、撤换和风险处置规则。B1 独立按指数计量。日账记录 `missed_open`，受影响的挂单在事件表记 `signal_unavailable_at_open`。

公开行情按交易日期归档，只有交易日历明确休市且行情无当日活动时才按休市跳过。双源对账由正式批次和备用行情触发，每半小时补查。明细在 `/var/lib/quant-cb-public-quotes/reconciled-v1`。合格范围内任一来源多出、缺少成交券或七个字段超出 0.00051 的容差，服务即报错。独立计算的纯债估值不进入七项成交行情比较。

飞书按事件和分片记录回执。坏报告独立重试，其余信号继续投递。故障按任务和退出状态归并，首次失败告警一次，持续一小时后的再次失败提醒一次，成功后通知恢复。退出 75 等待估值及正常的周任务延期不触发恢复通知。网络失败的通知保存在服务器，凭据从 systemd 的凭据目录读取。

## 私人看板与正股备用源

[部署、登录、日常检查和备用源核验](../docs/forward/board-and-reserve.md)。看板独立读取已通过核验的活动账本。备用转债、指数和三源正股日线归档随原有收盘任务触发，只有符合正式接续条件的正股日线可以在主备接口不可用时采用。

## 运行状态

日、周、月任务成功后触发独立核验。按活动版本检查日批次哈希、B1 首日前的指数收盘、上日挂单、当日成交与现金、收盘持仓、风险退出和每组 1,000 条 R 记录。核验不调用数据源，也不生成策略指令。命令可在服务器重复执行。

```bash
cd /opt/quant-cb/project
systemctl start quant-cb-observations.service
cat /var/lib/quant-cb-observations/status.md
systemctl list-units --failed 'quant-cb*'
journalctl -u quant-cb-public-compare.service -n 20 --no-pager
```

`status.json` 保留订单核销分类、F4 余额未知清单、C3 特征缺失、终止核实项、数据源替代记录和投递状态。双源对账凭证按输入哈希落在 `reconciled-v1/日期/批次/指纹/result.json`。异常按日期和原因摘要区分，旧采集状态不改写。仅有日期的公告仍按签署规则延迟生效。更正前后对照与性能测量见[本次核验记录](../docs/forward/integrity-2026-12.md)。

## 账户归因与研究隔离

运行核验通过后，同一观察服务在 `/var/lib/quant-cb-observations/attribution/活动版本/月份/截止日/` 写入独立报告、明细和凭证。正式月报推送只追加经核对的差额。观察服务不写模拟日账或正式发布目录。研究入口没有定时任务，不随账本自动训练。详见[查看归因与研究边界](../docs/research/forward-study.md)。

## 收盘权限与摘牌复核

保留 `/etc/quant-cb` 为 root 专用。安装脚本在下面创建 `terminal` 与 `reviewed-feed` 两个资料目录，属主 root、属组 quant-cb，权限 0750。资料子目录沿用 0750，资料文件用 0640，凭据仍为 0600。日任务在自己的 systemd 挂载命名空间通过 `/run/quant-cb-inputs/` 只读访问两类资料。估值探测只挂载 reviewed-feed。没有资料的日期允许没有文件，无法读取已有资料必须报错，不要放宽密钥目录权限。

若备用正股在转债摘牌日只返回盘前零成交报价，先核对主源和东方财富的转债摘牌日、转债成交、发行人名录、前一交易日的持仓和挂单，以及各正股来源的原文。只允许同一发行人无其他在市转债、无任何持仓或挂单、腾讯和东方财富均为当天盘前零成交、各源均无相反成交证据的情况。复核记录存到 `/var/lib/quant-cb-reserve/交易日/reviews/`。最新监控结果可以通过，原 `closing.json`、原始清单及报价不变，仍禁止用这一批正股行情自动接续。

跨日补审使用原始归档。若上一批仍失败且当前未到收盘，重新启动 `quant-cb-reserve.service` 会复核上一批。也可在项目根目录用下列命令检查已封账日期。已有凭证重复运行应一致。

~~~bash
sudo -u quant-cb env PYTHONPATH=src:scripts /opt/quant-cb/venv/bin/python -B -m server.reserve.collect --review-day 2026-12-14
~~~

## 主源中断

1. 每天 08:20 和 16:45 探测 11 个必需接口。估计到期日来自 `/etc/quant-cb/expiry.env`。主凭据和可选的独立备用凭据分别使用 `/etc/quant-cb/provider.env` 的 `TUSHARE_TOKEN` 与 `TUSHARE_BACKUP_TOKEN`，均只发往 Tushare。勿将秘钥写入仓库或命令行。配置后运行 `systemctl start quant-cb-provider-health.service`，检查 `/var/lib/quant-cb-provider-health/checks/` 最新一份中两组逐接口结果。
2. 主源调用失败先试备用凭据。经核实的等价导出可以放入服务器只读目录 `/etc/quant-cb/reviewed-feed/YYYY-MM-DD/API/查询摘要/`。查 `journalctl -u quant-cb@daily.service -g provider-continuity` 获取缺失的参数和摘要。使用 `forward_cb.continuity.key_for(api, params, fields)` 校验。目录内的 `response.parquet` 必须是完全相同的查询、字段和单位，`manifest.json` 必须含 `query_sha256`、`day`、`observed_at`、`verified_by`、`complete`、`units`、`sources`、`rows` 和 `response_sha256`。要求当日带时区观察记录、两处独立 HTTPS 来源、核实人、完整标记 true、单位 tushare、准确行数和实际 SHA-256。人工核实必须包括字段口径与双源差异。程序校验清单、时点、字段与数据完整性，不代替人工阅读来源。
3. 可回用已封存且覆盖全部请求日期的交易日历。公共收盘归档、公告备份分别在 `/var/lib/quant-cb-public-quotes` 和 `/var/lib/quant-cb-notice-backup`，不会用公开估值覆盖模型依赖的正式估值。缺必要输入则停止封存，等待修复。估值待发布由 15 分钟探测接管，其余故障按 systemd 限速重试。行情抽查冲突的前次原文保存在活动目录 `market-attempts`，未封存日期允许重新采集。已封存日必须走更正流程。
4. 恢复后按日、周、月顺序重启任务。先完成较早日期，遇到下一日故障时保留已完成结果。过了下次开盘才生成的信号不会补造开盘成交。近期余额披露按原窗口和 31 天重叠查询合并，迟到的披露使用实际观察日，同键金额冲突留待复核。已确认的修订经更正程序处理。

## 终止结算

对非标准终止事件，在相应观察日封存前准备 `/etc/quant-cb/terminal/YYYY-MM-DD.json`。字段为 `observed`（YYYYMMDD）、`verified_by` 和 `events` 列表。每行必须含 `ts_code`、`kind`、`ann_date`、`event_date`、`source_url`、`second_url`，两个来源应为不同站点。日期采用 YYYYMMDD，现金事件的 event_date 为支付日，按首次可用日与到期日中较晚的一天记账。

- `default` 仅在违约证据明确时用，必须设置 `nonpayment_confirmed` 为 true。单凭摘牌不能清零。
- `redemption` 另需 `is_call`，取公告到期赎回或公告实施强赎。`restructuring` 另需 `cash_limit_yuan`。均记录 `principal_per_bond`、`interest_per_bond`，有个人实收凭证才填 `cash_per_bond_net`。无实收额沿用利息扣 20% 的估算规则。超出重整全额现金档会暂停核实。金额分解见日账和月报的 `settlements.json`。

## Windows 异机备份与恢复

从仓库根目录运行，使用已验证主机密钥的 SSH 配置。远端共享锁只覆盖制作快照的过程。该命令在本机保存独立冻结库副本、压缩文件和摘要，验证解包及 SQLite 完整性后才返回成功。建议每次部署前后和月报发布后执行。脚本不上传数据，不创建 Windows 定时任务。

```powershell
.\.venv\Scripts\python.exe server/backup.py pull --host aliyun
$latest = Get-ChildItem data/offsite/*.tar.gz | Sort-Object Name | Select-Object -Last 1
$copy = Join-Path 'data' ('restore-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
.\.venv\Scripts\python.exe server/backup.py restore $latest.FullName $copy
.\.venv\Scripts\python.exe -m server.status --base $copy
```

仅向新目录恢复。若仓库缺少本地历史库，给 restore 增加 `--history data/offsite/实际摘要.duckdb`。备份含所有账本版本、已封存输入、在途任务和 SQLite 回执、公开行情与公告、权限检查与运行报告。系统服务、凭据、Git 仓库及可重建缓存不在数据包中。换机恢复需按 `backup.json` 的提交号检出代码，核实冻结库，独立供应凭据。先在隔离目录检查活动版本、逐日金额和回执。正式切换须暂停写入、保留旧数据、恢复运行用户权限，再执行安装核验和补跑。恢复演练不接生产消息端口。
