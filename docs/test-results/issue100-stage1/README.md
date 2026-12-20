# Issue #100 阶段一验收记录

日期：2026-12-21（Asia/Shanghai）

本阶段实现草稿来源 scope、客户端/部署适配器传递，以及 `dm` 外来源的蒸馏 fail-closed。另封住 #97 锚点 `cortex_add` 的即时写卡旁路：群聊与未知 scope 仍入队，但不立即写入活跃卡。未做管理统计接口、生产迁移或部署。

## 历史行分布

通过 SQLite `mode=ro` 打开 `/data/baize-cortex/baize.db`，并设置 `PRAGMA query_only=ON`；未运行迁移或写入。当前库尚无 `source_scope` 列，故这些行在迁移后均为 `NULL` / `unknown`，不能据此推断历史群聊数为零。

原始查询输出：

```text
source_scope_column=False
total_rows=2294
scope	phase_hint	year	count
unknown	<NULL>	2026	2188
unknown	approval	2026	2
unknown	explicit_addition	2026	104
```

## 测试原始结果

完整测试命令（适配器来源为只读的 #97 stage 4 前部署备份）：

```text
BAIZE_HERMES_ADAPTER_SOURCE=/data/home/.hermes/backups/cortex-plugin-pre-97stage4-20261220-151919.py .venv/bin/python -m pytest -q
```

完整运行摘要：

```text
1 failed, 489 passed, 1 warning in 22.81s
```

唯一失败为既有 Hermes `_detect_external_drift` 基线兼容问题，原始失败片段：

```text
____________ test_cortex_written_file_does_not_trigger_hermes_drift ____________
tests/test_issue105_pr2_hermes_lock.py:171: in test_cortex_written_file_does_not_trigger_hermes_drift
    assert out.returncode == 0, out.stderr[-500:]
E   AssertionError: Traceback (most recent call last):
E     File "/data/baize-cortex/tests/_hermes_store_worker.py", line 41, in <module>
E       drift = store._detect_external_drift("memory", raw)
E   AttributeError: 'MemoryStore' object has no attribute '_detect_external_drift'
E   assert 1 == 0
```

排除该单一已知基线后的完整其余套件：

```text
BAIZE_HERMES_ADAPTER_SOURCE=/data/home/.hermes/backups/cortex-plugin-pre-97stage4-20261220-151919.py .venv/bin/python -m pytest -q -k 'not test_cortex_written_file_does_not_trigger_hermes_drift'
489 passed, 1 deselected, 1 warning in 22.36s
```

唯一 warning 是 Starlette 提示 `httpx` 测试客户端弃用；与本变更无关。

## 适配器补丁

Hermes 插件实际部署源码位于仓库外；仓库只保存配套补丁 `deploy/hermes_plugin_issue100_stage1.patch`，没有改动部署副本。针对当前 `/data/home/.hermes` 部署副本的只读前向检查（`--dry-run --forward --fuzz=0`）原始输出：

```text
checking file plugins/cortex/__init__.py
```

实际部署须在合并后按仓库部署流程执行。
