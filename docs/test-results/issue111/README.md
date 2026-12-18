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
