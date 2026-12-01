# 前向账本更正

适用于已签署的前向模拟出现数据或执行错误。每次更正登记原因、首个受影响的交易日、代码提交号、替换的输入清单及重算区间。每日任务和更正任务共用文件锁。

1. 确定最早受影响的收盘或成交日期。若更正了首次信号日前的预热数据，从首次信号日开始。将执行修复代码提交并推送，服务器快进到该提交。数据更正可以使用当前已登记的代码。签署的配置、模型、候选规则和设计保持冻结。
2. 更正输入时，在独立目录准备完整的 `forward-inputs/YYYY-MM-DD/` 批次及其 `manifest.json`，有变动的原始行情和公告连同相应的 `market/YYYY-MM-DD/` 整段提供。批次结构与正式采集相同；程序逐项核对 Parquet、行情及公告文件哈希，并登记新旧清单哈希。纯执行修复省略 `--inputs`。
3. 在阿里云终端按实际事件替换下面的变量。使用唯一编号，服务用户需要读取补丁目录。示例只演示命令格式。

```bash
id=fix-YYYYMMDD-01
from=YYYY-MM-DD
reason='写明错误、发现方式、影响范围和修复证据'
code=$(git -C /opt/quant-cb/project rev-parse HEAD)
systemd-run --collect --wait --pipe --unit="quant-cb-correction-$id" \
  -p User=quant-cb -p Group=quant-cb -p WorkingDirectory=/opt/quant-cb/project \
  -p EnvironmentFile=/etc/quant-cb/provider.env \
  -p EnvironmentFile=-/etc/quant-cb/forward.env \
  --setenv=PYTHONPATH=/opt/quant-cb/project/src \
  --setenv=NUMBA_CACHE_DIR=/var/lib/quant-cb/forward-v1/numba-cache \
  --setenv=QUANT_CB_PUBLISH_SOCKET=/run/quant-cb-publish.sock \
  /opt/quant-cb/venv/bin/python -m forward_cb.corrections \
  --id "$id" --from "$from" --reason "$reason" --code "$code" \
  --inputs "/var/lib/quant-cb/staged-corrections/$id"
```

4. 核对 `/var/lib/quant-cb/forward-v1/corrections/<编号>/revision.json`。所有候选、基准及两档资金与两种频率的随机对照从受影响日期开始重新记账，直至最近已结账日。原始记账时间仍用于执行及时性检查。各受影响的已出月报随更正说明发布到 `runs/forward-v1/YYYY-MM/corrections/<编号>/`。
5. 成功发布后，`/var/lib/quant-cb/forward-v1/active.json` 指向新版本，此后日、周、月任务沿用该版本。原始账本、月报和中间版本均可按原路径复核。若发布中断，以相同编号和参数重试，程序从已封存的更正账本继续发布。若更正开始后又产生了新的日账，使用新编号覆盖完整影响区间。
