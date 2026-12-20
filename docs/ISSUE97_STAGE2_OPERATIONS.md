# Issue #97 第 2 阶段操作指引

本阶段只支持定案追加与墓碑定向修正，不执行任何生产卡片清理。对 `proj:10router` 的生产墓碑处理必须在修复合并、部署后，先由负责人审核 `dry_run` 输出并单独确认，之后才可执行。

## 定案追加

追加说明应使用 `mode=append`。旧定案与追加内容以空行分隔，版本递增并保留历史，不生成墓碑。MCP 工具 `baize_update_decision` 接受相同的 `mode`；缺省 `replace` 与旧客户端行为一致，适合确实取代旧定案并保留墓碑。

REST/CLI 示例：

```sh
curl -fsS -X POST "$CORTEX_URL/v1/living-state/decision" \
  -H "Authorization: Bearer $CORTEX_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"entity_id":"proj:10router","display_name":"10router","new_decision":"补充说明","mode":"append"}'
```

## 墓碑预览与修正

管理接口 `POST /v1/admin/living-state/tombstones` 沿用服务端 `authenticate()` 鉴权。每次请求必须且只能选择一种定位方式：

- `index`：墓碑数组的 **0 起始索引**，适用于已逐条核对内容后精确定位。
- `plan`：按墓碑 `plan` 完全匹配；没有匹配返回 `404`，多条匹配返回 `422`，此时改用索引。

`action` 为 `delete` 或 `edit`；`edit` 必须提供非空 `new_plan`。`dry_run` 缺省为 `true`，仅返回 `index`、`before`、`after` 和 `changed`，不会写库。

先读取并人工检查卡片，再用预览请求确认目标：

```sh
curl -fsS "$CORTEX_URL/v1/living-state/proj:10router" \
  -H "Authorization: Bearer $CORTEX_TOKEN"

curl -fsS -X POST "$CORTEX_URL/v1/admin/living-state/tombstones" \
  -H "Authorization: Bearer $CORTEX_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"entity_id":"proj:10router","action":"delete","index":0}'
```

**不要自动把预览切换为执行。** 生产环境必须先把 dry-run 返回的墓碑原文与索引交负责人确认；获得单独授权后，才可对完全相同的请求设置 `"dry_run":false`。执行时先在同一事务内将原卡快照写入 `living_state_history`（来源 `admin:tombstone`），再更新墓碑列表并增加卡片版本。响应同时保留被删/被改墓碑的原文和索引。接口只改墓碑列表，不改定案、metadata、别名、服务关联、图谱、其他卡片或冷归档。

卡片不存在返回 `404`；墓碑计划未找到返回 `404`；越界或负索引、重复计划匹配、定位方式缺失/冲突、编辑内容为空返回 `422`。生产清理不属于本 PR 的部署步骤。
