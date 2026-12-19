# Issue #114 部署与验收记录

## 现场复核

2026-12-19（Asia/Shanghai）读取 issue #114 全文并现场复核：主机时区为 `Asia/Shanghai`；`baize-cortex.service` 的 7 条 `Environment=CORTEX_*` 位于 `[Install]`，`systemd-analyze verify` 报告其被忽略；manager 环境仅有 `PYTHONPATH`/`PYTHONUNBUFFERED`，现役 PID `873` 的 `CORTEX_` 计数为 0；slowwave timer 的裸 `OnCalendar=*-*-* 19:00:00` 被按本地时区解释，下一次为北京时间 19:00。

## 修复

- 只移动 service 原有的 `Environment=` 行：将 `CORTEX_SYSTEMONE_*`、`CORTEX_LLM_URL`、`CORTEX_LLM_KEY`、`CORTEX_REASONING_MODEL` 从 `[Install]` 移入 `[Service]`，没有打印、复制或提交密钥值。
- 将 slowwave timer 改为 `OnCalendar=*-*-* 03:00:00 Asia/Shanghai`，并同步描述；保留 `Persistent=true` 与原触发服务。
- 执行 `systemctl daemon-reload` 后仅重启 `baize-cortex`，没有重启 Hermes 网关。

## 运行态验收

- `systemd-analyze verify /etc/systemd/system/baize-cortex.service` 不再报告 baize-cortex 的 `[Install]` `Environment` 警告。输出中仍有一个与本任务无关的既有 `hermes-feishu.service` 环境格式警告，已在原始证据中脱敏记录，未修改。
- Cortex PID `73360`，启动时间 `2026-12-19 23:51:43 CST`，`NRestarts=0`，`active/running`；`/health` 返回 `status=ok`、`recall_policy=explicit-dm-only-v1`、`day_judge=log_only`。
- `systemctl show` 显示全部 7 个 `CORTEX_*` 变量名；现役 `/proc/73360/environ` 显示 `CORTEX_LLM_URL`、`CORTEX_LLM_KEY`、`CORTEX_REASONING_MODEL` 及 SystemOne 变量，`CORTEX_COUNT=7`。值未写入证据或回帖。
- 从现役 PID 环境构造 `llm_client_from_env()`，结果为 `llm_client_is_none False`、类型 `OpenAICompatClient`；探针未发请求。
- `systemd-analyze calendar '*-*-* 03:00:00 Asia/Shanghai'` 下一次为 `Sun 2026-12-20 03:00:00 CST`，对应 `Sat 2026-12-19 19:00:00 UTC`；`systemctl list-timers` 同样显示 `Sun 2026-12-20 03:00:00 CST`。

## 受控副本演练

- 使用 SQLite Backup API 从生产数据库生成独立副本 `/home/tianxt/.hermes/backups/baize-issue114-drill-20261219-235614.db`，完整性为 `ok`；只在副本注入 1 条合成定案，生产数据库、WAL、旧备份与 `cold_archive/` 未修改。
- 使用现役服务环境构造 `OpenAICompatClient`，在副本的内存 `dry_run` 上执行 `DreamConsolidator`；真实 `chat` 路径调用 1 次，耗时 `0.087s`，总耗时 `0.09s`。
- 原始 JSON 的 `report.status=dry_run`、`would_archive_logs=1`、`would_update_states=["proj:issue114_slowwave"]`，没有写卡；`production_write=false`。
- 四道开关保持原值：`day_judge=log_only`、`fact_routing=log`、`batch_judge=false`、`memory_migration=dry_run`。演练未开启 `CORTEX_BATCH_JUDGE`，未在生产上运行会写卡的整理。

## 原始证据

- `runtime-evidence-20261219.txt`：现场复核、脱敏 `systemctl show`、进程环境名与计数、health、calendar、list-timers、Hermes 状态。
- `controlled-slowwave-copy-20261219.json`：受控副本演练原始输出。
