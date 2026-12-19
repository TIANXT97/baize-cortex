# Issue #97 第 2 阶段测试记录

环境：项目 `.venv` Python 3.13。测试使用临时目录或内存数据库；未触碰生产卡片或数据库。

- 专项与相邻回归：`PYTHONPATH=. .venv/bin/pytest -q tests/test_issue97_decision_append_tombstones.py tests/test_phase_a_auth_coverage.py tests/test_phase2_mcp_graph.py tests/test_issue78_tombstone_history_rollback.py` → **28 passed, 1 warning**。原始输出：[`focused-py313.txt`](focused-py313.txt)。
- 完整测试：`PYTHONPATH=. .venv/bin/pytest -q` → **1 failed, 474 passed, 2 skipped, 1 warning**。唯一失败 `tests/test_issue105_pr2_hermes_lock.py::test_cortex_written_file_does_not_trigger_hermes_drift`：当前 Hermes `MemoryStore` 没有 `_detect_external_drift`；此为既有基线，与本阶段无关。原始输出：[`full-py313.txt`](full-py313.txt)。
- 排除该已知基线项：`PYTHONPATH=. .venv/bin/pytest -q -k 'not test_cortex_written_file_does_not_trigger_hermes_drift'` → **474 passed, 2 skipped, 1 deselected, 1 warning**。原始输出：[`full-excluding-baseline-py313.txt`](full-excluding-baseline-py313.txt)。

唯一 warning 是 Starlette 提示 `httpx` TestClient 将弃用；本 PR 未修改其依赖或配置。
