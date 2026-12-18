# Issue #111 验收记录

## 实现

- 分支：`feat/111-injection-budget`
- 默认单轮注入上限：`4000` 字符；环境变量：`CORTEX_INJECT_MAX_CHARS`
- 服务端 `/v1/recall` 保持完整候选响应；仓库客户端和独立 Hermes 部署副本在最终注入边界执行同一预算器。
- 第一轮每张命中卡保留一条定案行，第二轮按原顺序补事实；最后一条超限行在预算内加 `…(已截断)`。
- `prefetch(as_text=False)` 与 Hermes `_last_recalled` 只保留实际注入行；Hermes `recall_status().count` 因此与渲染行数一致。
- 部署补丁：`deploy/hermes_plugin_issue111.patch`；对当前 `/data/home/.hermes/plugins/cortex/__init__.py` 以 `--fuzz=0` 干跑通过，补丁后源码 AST 解析通过。

## 测试原始结果

- `full-py313.txt`：完整套件 `461 passed, 1 failed, 2 skipped, 1 warning`。唯一失败是既有 Hermes 兼容基线：`MemoryStore` 缺少 `_detect_external_drift`，位于 `tests/test_issue105_pr2_hermes_lock.py`，与本次注入预算无关。
- `full-excluding-baseline-py313.txt`：排除上述既有基线文件后 `458 passed, 2 skipped, 1 warning`。
- `deployed-adapter-source-py313.txt`：以当前部署副本为源应用 #111 补丁，进程内渲染回归 `4 passed`；该测试验证适配器源码加载预算逻辑，不等同于已重启生产进程。
- `budget-benchmark.txt`：只读统计 `/data/home/.hermes/state.db` 最近 30 天的 726 个 `<memory-context>` 块，无原文复制。

## 三档实测对照

| 上限（字符） | 完整保留块 | 完整比例 | 按块截断后保留字符比例 | 字符减少 |
|---:|---:|---:|---:|---:|
| 2000 | 386 / 726 | 53.2% | 21.8% | 78.2% |
| 4000 | 522 / 726 | 71.9% | 34.0% | 66.0% |
| 8000 | 559 / 726 | 77.0% | 50.7% | 49.3% |

默认取 4000：完整保留比例已达到约 72%，同时比 8000 更严格地限制长尾注入；最终实际注入仍由两轮公平算法决定，不是简单按块硬切。

## 运行态边界

本轮未改动 `/data/home/.hermes` 运行文件，也未重启服务或 Hermes；当前运行态仍需在审核合并后按部署流程应用补丁、重启并重新执行进程内验收。仓库侧已验证补丁可应用且语法正确，不能据此宣称线上已加载。

## PR 审核跟进

2026-12-18，审核指出 `tests/test_issue108_hermes_adapter.py` 对已包含 #108 的部署副本再次运行 `patch` 时会自动反向应用，移除 Hermes DM 前置闸。已将部署补丁应用改为先识别已应用标记、仅使用 `patch --forward`，并增加「从未打补丁到应用，再重复执行仍不反向修改」的回归测试。当前部署源码上的适配器测试会复制源码到仓库内临时目录再验证；前后 SHA-256 相同，没有改动实际适配器文件。

同时补上超长定案行的最小渲染长度（保留至少一个正文字符和截断标记）、未设置环境变量时默认 4000 字符的直接测试，并更正 `prefetch(as_text=False)` 的预算后列表返回契约说明。

| 结果文件 | 范围 | 结果 |
| --- | --- | --- |
| `review-before-adapter-py313.txt` | 修复前在当前部署副本上复现审核指出的问题 | 1 failed，确认 group 恶意合成记忆被泄露；源文件哈希前后不变 |
| `review-focused-py313.txt` | 当前部署源码适配器、补丁幂等、预算、#108 与 #72 回归 | 26 passed，1 warning；部署源码哈希前后相同 |
| `review-full-py313.txt` | 修复后完整测试；随后排除既有 Hermes 基线文件复跑 | 完整：464 passed、1 个已知基线失败、2 skipped；排除基线文件复跑：460 passed、2 skipped、1 个无关 #78 时间戳边界失败 |

完整套件的唯一失败仍为 `tests/test_issue105_pr2_hermes_lock.py` 中 Hermes `MemoryStore._detect_external_drift` 缺失。排除该文件的复跑另遇 `tests/test_issue78_tombstone_history_rollback.py` 对 dry-run 与真实执行 `at` 时间戳做逐秒精确比较的边界波动（相差 1 秒）；完整套件同次运行中该测试通过。本次没有修改这两个范围外的测试或实现。

上述审核跟进记录描述的是合并前状态；随后已按本节部署流程完成适配器应用、服务重启和进程内验收。

## 部署后运行态验收（2026-12-18）

- PR #112 已 squash 合并到 `main`，合并提交：`c94281c01104744e7317ef0aefa407cd5c8f08cb`；本地 `main` 与 `origin/main` 一致。PR head 为 `7c8bd68`，合并前检查为 CLEAN，正文含 `Closes #111`。
- 适配器先备份后严格正向应用 `deploy/hermes_plugin_issue111.patch`（`--forward --batch --fuzz=0`），AST 解析通过。部署文件 SHA-256 为 `e72aa4228b9a29d33d7822d984e996239c5d3dcf3afc7aafb0a046cadbf87803`，mtime `2026-12-18 14:33:41 +0800`。
- Cortex 已通过 SQLite Backup API 备份数据库，完整性检查为 `ok`；备份 SHA-256 为 `efae95144d23c68d08d8feb9993923d608c2e0a7b99756f04b6482bddaf6ea4b`。
- Cortex PID `754265` 于 `2026-12-18 14:41:28 CST` 启动，`NRestarts=2`，`/health` 返回 `status=ok` 与 `recall_policy=explicit-dm-only-v1`。Hermes PID `756624` 于 `2026-12-18 14:53:42 CST` 启动，`NRestarts=2`；适配器 mtime 早于新进程启动。Hermes 使用延时后台任务重启，未打断当时正在运行的会话。
- 使用同版本 CPython 3.14.9 的 `sys.remote_exec`，在运行中的 Hermes PID 内通过生产 `plugins.memory` loader 加载 `CortexProvider`，随后仅构造隔离 provider 与合成输入：非 DM 最终渲染为空，DM 召回与预算通过，预算 `4000` 字符，渲染 `4` 行且 `_last_recalled=4`，截断标记存在；无网络/模型调用、生产数据库或 Outbox 写入。原始 JSON：`deployed-hermes-inprocess.json`；完整命令输出：`runtime-deployment-20261218.txt`。
- 部署后回归：`37 passed, 1 warning`。完整套件原始结果及唯一既有 Hermes 兼容基线失败仍按上文保留，未扩大范围；未处理 #100、#97、#64。
