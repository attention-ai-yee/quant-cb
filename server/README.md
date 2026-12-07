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
