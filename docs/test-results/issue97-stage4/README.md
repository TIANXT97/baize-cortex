# Issue #97 第 4 阶段

本阶段只实现活跃项目卡锚点目录，不改召回匹配算法、慢波配置、#100 或 #64。

## 设计

- 服务端新增 `GET /v1/living-states/directory?scope=...`，只返回 `entity_id`、`display_name`、`aliases` 和 `visibility`；只取 `ACTIVE`、`proj:` 卡，过滤 `proj:general_decisions`。
- 显式 `dm` 返回全部活跃卡；缺失、空值、未知和群聊 scope 一律按 `group`，只返回 `group_ok` 卡。客户端再次校验响应 scope、可见性、项目 ID 和保留名，保持 fail-closed。
- 客户端将结构化字段渲染为紧凑目录，最多 600 字符并在截断时标注省略数量；服务失败、超时或异常返回空目录。
- 目录挂在 Hermes 的 session 级 `system_prompt_block`，由 `deploy/hermes_plugin_issue97_stage4.patch` 接入。客户端按 `(session_id, scope)` 缓存成功和失败结果，因此同一会话不会每轮重复请求。

## 原始测试

- 专项与相邻回归：`BAIZE_HERMES_ADAPTER_SOURCE=/data/home/.hermes/plugins/cortex/__init__.py PYTHONPATH=. .venv/bin/pytest -q tests/test_issue97_stage4_card_directory.py tests/test_issue72_group_memory_gate.py tests/test_issue108_group_project_boundary.py tests/test_issue111_injection_budget.py` → **29 passed, 1 warning**。原始输出：`focused-py313.txt`。
- 完整测试：`PYTHONPATH=. .venv/bin/pytest -q` → **1 failed, 480 passed, 3 skipped, 1 warning**。唯一失败是既有 Hermes `MemoryStore` 缺少 `_detect_external_drift`，与本阶段无关。原始输出：`full-py313.txt`。
- 排除该既有基线项：`PYTHONPATH=. .venv/bin/pytest -q -k 'not test_cortex_written_file_does_not_trigger_hermes_drift'` → **480 passed, 3 skipped, 1 deselected, 1 warning**。原始输出：`full-excluding-baseline-py313.txt`。
