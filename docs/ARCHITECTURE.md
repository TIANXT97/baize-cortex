# 🏛️ 白泽·Cortex (Bai Ze Cortex) 架构设计白皮书

**工程标识**：`baize-cortex`  
**文档版本**：v2.1  
**审定人**：项目负责人  
**架构执笔**：架构负责人 (CTO & Chief Architect)  
**初版日期**：2026-10-20  
**最近同步**：2026-10-25（同步至 PR #59 / Issue #56 PR 2：candidate 核实按事实类/定案类分流；含 PR #57 / Issue #56 PR 1：批量判研切批空批防护与整步异常隔离；此前 2026-10-24 同步至 PR #54 / Issue #44 PR4：candidate 候选流与夜间批量判研状态机，含 PR #51 E 项沉淀通道、PR #49 门神熔断、PR #47/#48 红线 3 纠偏与 C 项验收勘误）  

> 每个功能 PR 合并后，本文档与 `README.md`、`docs/CHANGELOG.md` 需同步更新，并走 `docs/*` 分支 PR 合并，保证演进可追溯。

---

## 1. 认知哲学与范式跃迁

白泽 1.x 采用的“基于平铺表（Flat Table）的追加存储 + 向量检索”机制，在面对长周期多轮工程对话时，必然陷入三大致命困境：
1. **记忆污染（Memory Pollution）**：大量调试、报错、瞬态确认被视作等权事实入库，冲垮时效池；
2. **时态塌陷（Temporal Collapse）**：新旧方案在库内平权共存，检索引擎无法物理识别被推翻的陈年方案；
3. **联想僵化（Associative Rigidity）**：单步余弦相似度无法处理带有偏置或错词的跨跳工程检索。

白泽·Cortex（baize-cortex）确立了**“仿生认知双轨”**与**“双时态状态机”**的核心哲学：
- **人类记忆本质是模式补全（Pattern Completion）与重构（Reconstruction）**，不是录像带回放；
- **遗忘与睡眠修剪不是缺陷，而是系统维持抗熵增的最高算法**；
- **重大工程方案存在唯一现役真理**，必须与历史演进拓扑物理解耦。

### 1.1 架构铁律

- 存储只用 SQLite（WAL 模式，`PRAGMA foreign_keys=ON`，`synchronous=NORMAL`，`busy_timeout=30000`），零外部中间件；
- 不物理删除数据：热表清退前必须先无损写入 `cold_archive/*.jsonl.gz`；
- MCP 层为手写 JSON-RPC 2.0（协议 2024-11-05）；
- 所有外部 API 调用严格 Fail-open：网络故障绝不阻塞主系统交互；
- Schema 只做增量加法迁移，对存量数据与旧客户端零影响。

---

## 2. 四层物理正交存储模型 (Storage Topology)

底座坚持**纯嵌入式、单文件 SQLite WAL 模式**，内存预算 500MB~1GB。

### 2.1 Layer 0: 瞬态草稿流 (Episodic Scratchpad)
- **表结构**：`scratchpad_log (id, session_id, role, raw_text, phase_hint, noul_score, created_at)`，Phase A 起增补见 §2.5；
- **特性**：微秒级追加，零向量化，零阻断；
- **生命周期**：夜间慢波合成时，被折叠的记录先无损冷归档再清退；未折叠的草稿继续留在热表；
- **清洗接口与保留期（Issue #100）**：`POST /v1/admin/purge-scratchpad` 默认 `dry_run=true`；未传 `before_date` 时默认只筛选早于当前 UTC 时间 30 天的行（`DEFAULT_PURGE_RETENTION_DAYS`），传入时使用显式截止日期。真实清洗前先归档至 `cold_archive/purged_*.jsonl.gz`，再分块（每块 500）在同一事务内删除。过滤条件 `before_id`、`role`、`before_date` 为 AND 关系；`before_date` 严格小于比较，格式必须是 `YYYY-MM-DD HH:MM:SS`，带 `T` 的 ISO 格式或非法日期返回 `422`。`dry_run` 返回 `matched`、完整 `ids`、最多 10 条 `sample`、截止时间与 `matched_by_source_scope`，不落任何删除；
- **来源隔离与待固化保护（Issue #34 / #100）**：仅 `source_scope='dm'` 的 phase 标记行与 `judge_status='pending'` 行默认豁免自动 purge；`group` 与未知来源（`NULL`）满 30 天后按普通行清理，不因 phase/pending 永久保留。DM 普通行同样按 30 天窗口处理。`protected_pending` 只计入筛选范围内受保护的 DM 行，`include_pending_phase` 标明显式放行状态；只有显式传 `include_pending_phase=true`（CLI 为 `--include-pending-phase`）才解除 DM 保护，仍先写冷归档再删除，归档行保留 `phase_hint`。该策略可能清除历史 group/未知相变输入，这是 #100 明确批准的 30 天保留策略；不删除任何卡片、图谱或冷归档；
- **批量判研状态机（Issue #44 PR4，红线 2）**：`scratchpad_log` 增量新增 `judge_status`（`pending` / `done` / `failed`）、`retry_count`、`judge_source` 三列。历史存量行为 `phase_hint` 与 `judge_status` 双 NULL，**永不自动批量判**（防存量回填风暴）；`CORTEX_BATCH_JUDGE` 开启时新写入的普通 user 行置 `pending` 进入夜间判研管线，关闭时保持 NULL（与历史同语义，可被默认 purge 清退）。判为闲聊的行 `judge_status='done'` 且 `phase_hint` 保持 NULL（`RECENT_TURNS_CONTEXT` 契约不破坏）；重试 3 次仍失败的行入 `failed` 终态，**不参与任何召回层**（`COALESCE(judge_status,'') <> 'failed'`），可随 purge 清退（有冷归档）。purge 默认豁免同步扩展至 `judge_status='pending'` 的行（未判完被删=记忆丢失）；`POST /v1/admin/backfill-judge` 提供一次性存量回填：必须显式时间窗 + 条数上限，默认 `dry_run` 出清单；
- **一键归档脚本**：`python -m baize.cortex_purge --db baize.db --days 30`，默认 dry-run，加 `--execute` 才真正归档并删除，`--days` 默认 30，`--include-pending-phase` 默认不带且只影响 DM 待固化行，数据库不存在时退出码 2。冷归档 jsonl 逐行含 `category`、`reason`，可 `gzip -d` 还原。

### 2.2 Layer 1: 项目活体状态卡 (Living State Vault)
- **表结构**：`living_states (entity_id PRIMARY KEY, display_name, version, status, current_decision, metadata_json, tombstones_json, updated_at)`；
- **特性**：一项目一文档，硬上限限制在 20~30 个核心工程实体；
- **查询复杂度**：$O(1)$ 主键直连，直接旁路所有图检索与向量比对；
- **展示名保护**：`display_name == entity_id` 视为“黑户”，慢波合成或 `POST /v1/admin/backfill-display-names` 可将其转正为自然语言名称；已有的良好名称不会被覆盖；
- **可见性（Issue #72；Issue #108 收紧）**：`metadata.visibility` 只作历史标记与兼容字段（缺省即私人），**不再**授权群聊召回项目卡——项目记忆仅对显式 DM 召回（见 §3.2）。`LivingStateManager.set_visibility` 只改该键，不动版本、定案与 `updated_at`；管理入口为 `POST /v1/admin/living-state/visibility`（见 §8.1）。夜间整理与 `update_decision` 合并 metadata 时保留该键，`seed_initial_assets` 重新写入时同样保留已有的值。非 DM 范围不返回卡片 `facts`、墓碑或其它项目内容（见 §3.2）；
- **自动墓碑（Issue #78）**：`LivingStateManager.update_decision` 在新定案替换旧定案时给旧定案留一条墓碑，记在 `tombstones_json`。字段：`plan`（被取代的方案文本）、`killed_reason`、`version`（被替换的版本号）、`superseded_by`（新定案的前 200 字）、`at`（UTC，`YYYY-MM-DD HH:MM:SS`）、`source`（改动来源）、`source_log_ids`（仅夜间整理会带，折叠的草稿行 id，最多 20 个）。显式传入 `superseded_plan` 时按它留一条（`killed_reason` 缺省为「推翻更新」）；自动留的那一条 `killed_reason` 固定为「被新定案取代」，只在旧定案与新定案不同（规范化空白后）、且没有被显式墓碑覆盖时才留。「覆盖」指显式墓碑的文本与旧定案相等，或一方包含另一方且较短的至少 2 个字（`tombstone_covers`）。新建卡、旧定案为空、仅空白差异、定案没变（只改 facts / 别名 / 展示名）都不留；旧格式的墓碑（没有 `superseded_by` / `at` / `source` / `source_log_ids`）照常加载；
- **追加定案与墓碑修正（Issue #97 第 2 阶段）**：`update_decision(mode="replace")` 是默认模式，旧客户端行为不变；`mode="append"` 以空行分隔追加内容，照常递增版本并保存旧卡历史，但绕过显式与自动墓碑。HTTP `POST /v1/living-state/decision` 与 MCP `baize_update_decision` 暴露同一模式。管理端点 `POST /v1/admin/living-state/tombstones`（鉴权，默认 `dry_run=true`）按 0 起始索引或墓碑 `plan` 精确匹配单条执行删除/编辑；内容匹配不唯一返回 `422`。实际变更前先快照历史（`admin:tombstone`），递增卡片版本，仅改墓碑列表；定案、metadata 与图谱不变。生产清理按 `docs/ISSUE97_STAGE2_OPERATIONS.md` 先预览，须负责人另行确认后执行；本阶段不直接改生产数据；
- **墓碑与 `decided_as` 的关系**：两者各自独立。墓碑在卡片里记录文本和原因；`decided_as` 边在图谱里记录哪个方案节点是现行方案及其时态。夜间整理（以及回滚）为现行定案建方案节点（`plan_node_id`，即 `sha1(实体|定案文本)` 的前 12 位，该哈希口径不可改，否则已有的边会失联）并连 `decided_as` 边，同时把指向旧方案的现役边置为失效。通过 `POST /v1/living-state/decision` 或 MCP 直接改定案时只写卡片（留墓碑、存历史），不写图谱；
- **卡片历史（Issue #78）**：每次卡片内容变化前，先把旧版本存进 `living_state_history`（§2.6），再改卡；
- **回滚（Issue #78）**：`POST /v1/admin/living-state/rollback`（鉴权，`dry_run` 默认 `true`）把卡片恢复为某条历史快照。目标：缺省为最近一条内容与当前不同的快照（比较展示名、定案、metadata（忽略 `visibility`）、墓碑）；`to_version` 取该版本号最新的一条；`history_id` 精确指定；二者同时给返回 `422`，目标不存在 `404`。恢复展示名、定案、metadata、墓碑；版本号继续递增（当前版本 + 1），不复用；在 `BEGIN IMMEDIATE` 事务里先把回滚前的状态存一份历史（来源 `rollback`），所以回滚本身也能再回滚。内容与当前相同（响应 `changed: false`）时不落库、不涨版本。**可见性保留当前值**：`visibility` 是用户手动设定的访问控制而不是定案内容，按历史恢复会让一次回滚悄悄改变群聊可见范围，所以写回时用当前值（响应 `visibility_kept`）。图谱：只对已经有 `decided_as` 边的实体，把现役边同步到恢复后的定案（响应 `graph` 为 `would_sync` / `no_decided_as_edges` / `unchanged` / `synced`）。不碰草稿流和冷归档，不恢复 `status`；
- **别名库**：`metadata.aliases` 增量取并集，永久保留；纯通用词（记忆/方案/项目/系统/服务/配置/记录/问题/时间/数据/工具）经黑名单**精确匹配**禁止入库，已入库的在该卡下次被慢波触碰时自动清洗，不误伤「时间机器」类长词（Issue #44 CTO 裁决，PR #47）。

### 2.3 Layer 2: 双时态实体拓扑图 (Bi-temporal Graph)
- **表结构**：
  - `graph_nodes (node_id PRIMARY KEY, label, node_type, properties_json, created_at)`
  - `graph_edges (edge_id PRIMARY KEY, src_id, dst_id, rel_type, weight, valid_at, invalid_at, created_at, expired_at)`
- **时态语义**：
  - `valid_at` / `invalid_at`：事实在现实世界中的有效时间区间；
  - `created_at` / `expired_at`：系统记录与标记该事实的时间区间；
- **切片规则**：检索时必须强制执行有效子图切片（Active Subgraph Slice），由视图 `v_active_graph_edges` 提供：
  $$\mathcal{G}_{active} = \{e \in \mathcal{E} \mid e.invalid\_at \text{ IS NULL and } e.valid\_at \le \text{datetime('now')}\}$$

### 2.4 Layer 3: 慢波合成睡眠 (Dream Consolidation)
- **机制**：离线批处理，由 `POST /v1/sleep/consolidate`、`python -m baize.core.consolidator` 或 MCP 的 `baize_consolidate_sleep` 触发；三条入口的 System 2 配置来源相同（见 §6.2）。
- **流程**：
  0. 批量判研（Issue #44 PR4，`CORTEX_BATCH_JUDGE` 开启时）：`BatchJudgeRunner` 捞 `judge_status='pending'` 的 user 行，按会话切片 10 条/批（批不跨会话，缓解锚定效应）、每条裁 300 字符交 System 2 判相态，批次 ID/条数严格校验；approval/rejection 需 `confidence>=0.9`，高 noul 事实与弱信号计划进 candidate；单批失败重试上限 3 次后入 `failed` 终态，不阻塞折叠；切批对 `session_id IS NULL` 的行同样成立（`ORDER BY session_id` 把 NULL 排最前，Issue #56 P0-1）。整步异常隔离（Issue #56 P0-2）：`run()` 抛出的任何异常都会先 `rollback` 未提交批次、记 WARNING（logger `baize.consolidator`），报告 `batch_judge` 返回 `{"status": "failed", "error": ...}`（截断 200 字符），后续折叠照常执行——增强项无权击杀主流程；
  1. 阶段一，锁内取快照（Issue #87）：读取 `phase_hint` 非空的待处理草稿、显式笔记的归卡调度记录、全部现役卡和每张卡的指纹 `(version, updated_at, current_decision)`，存入内存快照后立刻放锁；
  2. 阶段二，锁外分析并调模型：只读内存快照，按实体分组、判定授权批准门，调用 System 2 抽取定案、核实 candidate、确认无锚点显式笔记的主体（原始名称候选与独立主体证据）；这一段不再碰共享的数据库连接，召回与写入不被挡住；
  3. 阶段三，锁内复查并回写：开写事务（`BEGIN IMMEDIATE`）后先复查——来源草稿行必须仍在、未过期、`phase_hint` 未变，目标卡的指纹必须与快照一致；任一不满足就整组跳过，草稿行留到下次，并在报告的 `skipped_changed` 里记一笔。通过复查的部分，先把将被折叠的记录写入唯一命名的 gzip 归档并 `fsync`，再在同一事务里更新 `living_states`、写图谱节点与 `decided_as` 边、失效旧边，并只删除本次真正折叠的记录 ID；
  4. 失败整体回滚，热表数据不丢；被跳过的组不是错误，下次整理会重新分析。
- **模型分工**：配置了 `CORTEX_LLM_URL/KEY` 时由 System 2 抽取 `decision / superseded / display_name / aliases`；未配置或调用失败时，定案抽取可降级为正则规则，无锚点显式笔记则暂缓归卡。
- **全局锁与整理互斥（Issue #87）**：HTTP 服务的所有端点共用一个 `threading.Lock` 和一个数据库连接。整理只在阶段一和阶段三持有该锁（`run_consolidation(..., lock=lock)`），System 2 调用都在锁外；此前整理整段持锁，每次模型调用都会挡住召回和写入。命令行与 MCP 使用各自独立的连接，不传锁。批量判研同理：每批先锁内读待判行，锁外调模型，锁内只对仍是 `judge_status='pending'`、`phase_hint` 仍为空且未过期的行写回。
- **整理专用互斥**：真实整理走进程内的非阻塞互斥（`DreamConsolidator` 实例上的 `threading.Lock`），拿不到就立即返回 HTTP 200 的 JSON：`status: "busy"`、`message`、`archived_logs: 0`、`updated_states: []`、`archive_file: null`、`skipped_explicit: []`、`batch_judge: {"status": "busy"}`、`candidates: {"verified": 0, "rejected": [], "skipped": []}`，不排队、不重复整理。互斥只在同一个服务进程内有效：MCP 每次调用新建 `DreamConsolidator`、命令行是独立进程，都不共用这把互斥，靠阶段三的复查保证不覆盖对方的改动，最坏情况是重复花一次模型调用。
- **dry_run**：`dry_run=true` 不占用整理互斥，不运行批量判研（`batch_judge: {"status": "skipped_dry_run"}`）。预演读取已有调度进度，仍可能调用 System 2，但不推进队列、不清退来源、不写冷归档。有写卡计划时在事务内执行 SQL 试写再整体回滚，并非全程只读。返回 `status: "dry_run"`、`dry_run: true`、`would_archive_logs`、`would_update_states`、`changes`。
- **返回值字段（Issue #87 新增）**：`skipped_changed`——`list[object]`，仅在非空时出现（真实整理与 `dry_run` 都可能有），每项为 `{"entity_id": string, "reason": "card_changed" 或 "source_rows_changed"}`，表示该实体这一组复查未通过被整组跳过；`message`——`string`，仅在 `status` 为 `busy` 时出现；`status` 多一个取值 `busy`。原有字段（`status`、`archived_logs`、`updated_states`、`archive_file`、`skipped_explicit`、`batch_judge`、`candidates`，以及 `dry_run` 下的字段）的名称、类型和含义不变。
- **dry_run 预览怎么做到不写库（Issue #78）**：预览与真实整理走同一段回写代码（`_apply`），所以墓碑和版本号与随后的真实执行一致；区别只在阶段三：预览在写事务里回写、收集变更后 `ROLLBACK`，不提交、不写冷归档、不跑批量判研。`changes` 每项：`entity_id`、`change`（`new_card` / `facts_or_aliases_only` / `decision_replaced` / `decision_unchanged`）、`version_from`、`version_to`、`decision_from`、`decision_to`、`tombstones_added`（本次会新增的墓碑列表）、`facts_added`、`aliases_added`、`folded_log_ids`（会被折叠的草稿行 id）。
- **无锚点定案兜底（Phase 8）**：授权批准且不带 `proj:` 锚点的记录，依次归入同会话最近出现的实体、30 分钟内最近更新的 ACTIVE 实体，兜底为 `proj:general_decisions`，不再滞留热表。
- **决策清洗**：定案文本去除半角 `:`、全角 `：` 与首尾空白。
- **candidate 候选核实（Issue #44 PR4，红线 1）**：`phase_hint='candidate'` 的行（白天快速规则或夜间批量判产出——`noul>=0.8` 的事实类、或 `decision_approved` 但 `confidence<0.9` 的疑似计划）由 System 2 二次核实：通过则并入对应卡 `metadata.facts`（携带 noul 溯源），否决则归档清退并计入报告 `candidates.rejected`；全程不写 `decided_as` 边、不进墓碑、不改写 `current_decision`（**严禁参与定案冲突覆盖**）。召回侧以 `CANDIDATE_UNVERIFIED` 通道降权透出（见 §3.2）。无 System 2 时候选保留待下次并计入报告，不静默丢弃。
  - **按来源类型分流核实（Issue #56 P1-3）**：批量判入流时在 `category` 列记录候选类型——弱信号定案（`decision_approved` 且 `confidence<0.9`）记 `decision`，高 noul 事实记 `fact`；历史 `category` 为 NULL 的候选按 `fact` 处理。事实类问「是否可固化的客观事实」；定案类问「是否一次正式定案、定的是哪件事、归属哪个实体」，返回 `is_decision / subject / entity`，避免真定案因「不是客观事实」被否决。核实通过的定案类条目以 `category=decision`（及 `subject`）并入 facts，红线 1 不变。否决条目在 `candidates.rejected[*].reject_reason` 区分「核实为非客观事实」与「核实为非正式定案」；`candidates.skipped` 仍表示「保留待下次核实」，不区分类型。插件侧（白天）写入的 candidate 目前不带类型，待 P2-5 经 `/v1/scratchpad/log` 可选 `category` 字段补齐。
- **定案与推翻记录（Issue #75）**：分析前剔除 `expired_at` 非空的记录，避免软删除后仍参与夜间折叠。

#### 显式笔记归卡（Issue #25、#130 第一阶段，PR #131）

`DreamConsolidator._merge_explicit` 单独处理 `phase_hint='explicit_addition'`，不走授权批准门，也不回退到最近实体或 `proj:general_decisions`。第一阶段不涉及普通对话提炼、历史回填或新旧事实冲突解决；同属性冲突、明确取代与可变状态暂缓见下文。

1. **先看来源**。只有私聊（`source_scope='dm'`）可归卡。群聊和未知来源即使带锚点也不调模型、不写卡。整理时跳过已被推翻（`expired_at` 非空）的笔记；未命中合法开头锚点时，还会排除探索或疑问表述。
2. **再看开头锚点**。`proj:` 开头的实体名或别名唯一命中有效卡时直接归卡，无需模型确认，`cortex_add` 可当场写入。锚点未知或有歧义时暂缓，不改用名称猜测或模型选卡。保留名 `proj:general_decisions` 不直达，按无锚点处理。
3. **无锚点时确认主体**。`_route_fact(..., require_system2=True)` 只把名称匹配当作候选。System 2 判断笔记实际描述的主体，不能仅凭附件、备份路径、依赖清单或对比中顺带提及的名字归卡；模型返回有效实体后，还必须同时满足原始名称候选非空且包含目标、独立主体证据包含目标（见下文 Issue #141 小节）。

| 名称匹配结果 | 可接受的模型选择 |
| --- | --- |
| `pick_winner` 选出明确领先者 | 只能确认该卡，不能改选第二名 |
| 有候选但无明确领先者 | 只能从命中的候选中选一张 |
| 无名称候选 | 不写卡；即使模型返回有效实体也以 `model_no_subject_evidence` 暂缓 |
| 有命名候选但原始目标不在候选 | 以 `model_candidate_mismatch` 暂缓，不写卡；首次失败退避 6 小时 |
| 原始候选通过，但独立主体证据为空 | 以 `model_no_subject_evidence` 暂缓，不写卡；实际调用后记公平进度、零冷却，不进入失败退避 |
| 独立主体证据非空但不含目标 | 以 `model_candidate_mismatch` 暂缓，不写卡；首次失败退避 6 小时 |

- **时效与失败**：按 UTC 计算自 `created_at` 起已过的整天数。超过 14 个整天（满 15 天起）或时间缺失、类型错误、无法解析时，不调模型。目录为空、模型不可用、调用预算耗尽、超时、调用失败、返回空值或无效实体、选择与候选不符（`model_candidate_mismatch`）、无独立主体证据（`model_no_subject_evidence`）均暂缓，不按名称补写。
- **整理报告**：`routing.items` 中，无法确认记为 `pending`，保留原因与 `model_answer` 供排查。默认 `CORTEX_FACT_ROUTING=log`，模型确认后也只记建议（`would_route`）。两者都保留来源记录，本次整理不写卡、不归档该行。只有显式设置为 `apply` 才允许模型结果进入写卡流程；当前仍未开放无锚点自动写入。合法锚点直达不受此开关限制。
- **实际写入**：同卡本轮新增事实及对应的 gzip 归档来源按 `(created_at, id)` 升序排列，不按调用顺序，也不重排已有 `metadata.facts`。保留来源 id、`category` 和 `reason`，不改写 `current_decision`。写卡和清退已归档来源在同一 `BEGIN IMMEDIATE` 事务内完成，数据库回滚不撤销已落盘的归档文件。

#### 无锚点显式事实的跨轮调度（Issue #133，PR #134）

每轮选卡仍最多 **10 次**，失败也占一次。自创建本轮预算起满 **480 秒**便不再发起新的选卡调用，不中断已发出的请求。未尝试的行按创建时间（不晚于当前时间）、有进度的行按上次尝试时间混排；时间相同时先选尝试次数少的，再按来源 ID 升序。合法锚点直达不消耗选卡预算，也不受旧冷却限制。

`routing.summary.model_calls` 统计本轮实际调用次数。逐条看 `routing.items[].model_attempted`，待处理原因汇总见 `routing.summary.pending_reasons`：

| 本轮结果 | 调度行为 |
|---|---|
| `model_cap` / `model_deadline` | 次数用完或已到期限，未调用，不计尝试或失败。来源隔离、超龄、坏时间和模型不可用也不增加尝试次数。 |
| `model_retry_wait` | 输入未变且尚未到 `next_retry_at`（UTC），不调用，不延长等待。到期后重新参与排队，不保证立即调用。 |
| `model_failed` / `model_unknown` / `model_candidate_mismatch` | 调用异常、答案无法确认，或原始候选非空但模型目标不在候选、或独立主体证据非空但不含目标。连续出现这些结果时依次等待 6、12、24、48 小时，之后保持 48 小时上限。 |
| `model_no_subject_evidence`（已实际送模且模型返回有效实体） | 仅在模型有效选卡后：原始名称候选为空，或原始候选通过但独立主体证据为空。这两种情况保留草稿、不写卡、不归档；记录 `last_outcome`、`attempts` 加一，`last_attempt_at` 与 `next_retry_at` 同为当前时刻（零冷却、参与公平轮转），不进入模型失败退避。未实际送模与 `dry_run` 不记进度；模型缺省、失败、空答案仍分别记原结果，不改判为无主体证据。 |
| `would_route`（正式 `log`） | 已真实调用并得到建议，建议仍不写卡；输入不变时冷却 48 小时。正式 `log` 可持久化调度状态。 |
| `anchor_missing` / `anchor_reserved`（`CORTEX_UNANCHORED_EXPLICIT=defer`） | 显式笔记缺合法开头锚点或使用保留锚：不调选卡模型、不记调度进度、不写卡、不归档；草稿保持可召回。 |
| `attribute_conflict` / `attribute_unparsed`（已实际送模） | 进入冲突守卫后暂缓。记录 `last_outcome` 为对应原因、`attempts` 加一，`last_attempt_at` 与 `next_retry_at` 同为当前时刻：冷却为零，下一次整理即可重新判断；不进入模型失败退避，不写卡、不归档。未实际送模与 `dry_run` 不记进度（合法锚点直达既不消耗预算也不受此调度限制）。 |

`log` 模式真实送模的 `would_route` 只是模型建议：它按上表冷却并持久化自身调度进度，但不进入 `_FactConflictGuard` 事实表，不参与同批冲突采信，也不改变后续合法锚点或 candidate 的真实写卡判定。

调度以输入哈希关联正文、有效卡目录（实体 ID、展示名、别名）与模式；这些输入变化后旧冷却不再阻止重新判断。模型调用仍在锁外。写事务重查来源行、现役卡目录和调度快照。若目标卡在调用中变化，弃用旧答案、不写卡、不归档；仍有效且没有更新调度进度的被尝试来源记下 `card_changed` 进度以轮转重试。来源内容变化、删除、目录变化或其它 worker 已推进时，不覆盖对应状态。独立 worker 在提交前仍可能重复发起模型调用，复查不提供外部调用的恰好一次保证。

SQLite 通过 `schema.sql` 的 `CREATE TABLE IF NOT EXISTS scratchpad_routing` 增量创建一行式调度表，以来源 ID 外键关联热表，不做回填、不改已有列。来源清退后调度行随外键级联清理。回退旧版时无需删表，但旧代码忽略进度，公平轮转和冷却随之停用；重新升级可继续读取留下的行。

#### 无锚点显式事实的独立主体证据（Issue #141，PR #142）

针对无锚点显式事实，模型返回合法已知实体不再单独作为写卡依据；`DreamConsolidator._route_by_name_or_model` 在模型有效选卡后同时校核原始名称候选与 `baize/core/fact_router.py` 的 `subject_name_evidence` 独立主体证据。不新增表、列、接口、模型或预算阈值。

- **原始候选硬约束**：模型目标必须属于原始 `rank_entities` 候选（有明确领先者时只能是该卡；有候选但无领先者时只能从命中卡中选）。仅模型返回有效实体后，按 `consolidator.py:868–884` 的顺序判定：（1）原始候选为空（`name_result=no_match`）→ `model_no_subject_evidence`（即使日期元数据剥离出名称也不放行，绝不靠剥离前缀凭空造出主体）；（2）原始候选非空但目标不在其中 → `model_candidate_mismatch`；（3）原始候选通过后独立主体证据为空 → `model_no_subject_evidence`；（4）独立证据非空但不含目标 → `model_candidate_mismatch`。第 1、3 项是无证据，第 4 项不是“无证据”，而是已有主体证据但模型选错卡；第 2、4 项属于目标不符。
- **原因与调度对照**：`model_no_subject_evidence`（仅第 1、3 项）在实际调用后只记公平进度、零冷却、不进入失败退避；`model_candidate_mismatch`（第 2、4 项）沿用模型失败退避，首次等待 6 小时，随后 12 / 24 / 48 小时。例：「家用主机验收完成。附件存放于 FileBox。」固定选 FileBox：原始候选包含 FileBox，但独立证据只支持家用主机，属第 4 项 `model_candidate_mismatch`，首次退避 6 小时。
- **独立主体证据**：`subject_name_evidence` 只认在分句开头作为主体的卡名（支持明确主语并列、明确项目标题及文档中可确定的引号内项目名称），展示名与别名一致参与；排除后置限定、仅作工具/用途（如 `仅用于`、`作为`、`属于`）、存储位置、引用/历史回顾/转引/对比等非主体角色。字段标签（`附件路径：`、`备份路径：`、`参考文档：`、`引用：`）与值保留关联，冒号与换行不把字段值变成新主体；有界引文（`“”`、`「」`、`『』`、`‘’`、`"`、`《》`）内标点不切出新主体，引号未闭合保守返回空证据，引用外真实断言仍保留；名称后紧跟路径/文件类标点（`/`、`\`、`.`、全角 `／`）不当作主体谓语。仅分句开头的明确日期/时间元数据前缀可剥离（`YYYY-MM-DD`、`YYYY/MM/DD`、`YYYY.MM.DD`、中文年月日、可选时间戳 `T`/`t`/空格及括号/空白分隔），无分隔符 ASCII 粘连串（如 `2026-12-01FileBox ...`）不制造名称或证据。
- **合成对照**（仅示例，非真实数据）：
  - 正例：`FileBox 的缩略图生成已完成。`、`FileBox：缩略图生成已完成。`、`2026-12-01T12:30:00 FileBox 的缩略图生成已完成。`、`FileBox 附件上传大小限制 20 MB。`（有/无「的」及之后的同属性冲突守卫）、`引用：“第一段。历史记录。”。FileBox 的缩略图生成已完成。`。
  - 反例：`RiverLab 的缩略图生成已完成。`（第 1 项零候选，模型回有效实体仍 `model_no_subject_evidence`）、`FileBox 仅用于存放附件。`、`FileBox 仅在历史回顾中被引用。`、`FileBox 相关附件已清理。`、`FileBox 相关附件存放于 FileBox。`、`引用：“第一段。FileBox 已完成验收。”`、未闭合引文、`附件路径：FileBox/hosts。`、`备份路径：\nFileBox/hosts。`、`2026-12-01FileBox 版本已经停用。`、`FileBox/hosts` 均留草稿、不写卡、不归档。
- **保守漏判与边界**：本门以保守为先，名称候选为空（如纯隐式主体「这台双网口主机的验收已完成。」）或卡名仅出现在附件、路径、引文、工具等角色时保留原草稿，宁可少写也不伪造主体证据；它是保守确定性门，不是完整自然语言解析器，不承诺识别全部自然语言或准确率。合成例与离线重放仅作诊断信号，不作准确率承诺。合法开头锚点直达、candidate 核实路径（`require_system2=False`）、显式笔记先于 candidate、冲突守卫/`supersedes_id`/来源序均保持不变；`log` 模式模型确认仍只记 `would_route` 建议，默认 `CORTEX_FACT_ROUTING=log`、`CORTEX_BATCH_JUDGE` 关闭，生产未开放无锚点自动写卡、未部署或重启。能力已随 PR #142 合并。
- **旧计划与后续完成证据（Issue #141 第二项，PR #157）**：无锚点显式事实经模型归卡（`via="model"`）写入前，`baize/core/plan_lifecycle.py::plan_completed_later` 做确定性词法检查（不调模型、不加表/列）。条件：① 本条是当前待办 / 计划语义（计划、打算、准备、待办、下一步要、还没做…），非疑问 / 探索句，非历史回顾（「之前计划过」「原计划」等不算）；② 目标卡已有 `created_at` **严格更晚**的 facts，或同批按 `_fact_order` 排在后面的同卡记录，文本带完成语义（已完成、做完了、搞定、上线、修复…），且与计划**同对象同主题**（复用 `fact_conflicts.attributes_match` 并核对具名对象标识一致——RiverLab 的完成不会算给 FileBox）。命中 → 留草稿、`routing` 记 `pending` + `reason="plan_completed_later"`，`skipped_explicit` 记 `kind="deferred"` 与中文提示「这条计划已有更晚的完成记录，留在草稿待核实」，计入 `routing.summary.pending_reasons`。**不授予取代**：不写 graph edge、不动旧事实的 valid/invalid/expired、不改 `current_decision`、不写 `supersedes_id`。锚点直达、candidate / 笔记路径、`supersede()`、独立主体证据（#142）与 `CORTEX_UNANCHORED_EXPLICIT=defer` 闸门均不变。局限：词法保守，可能漏同义改写；同批同秒仅按 `_fact_order` 的 id 分胜负；已入库证据必须严格更晚。

#### 无锚点显式事实暂缓闸门（CORTEX_UNANCHORED_EXPLICIT=defer）

`DreamConsolidator._merge_explicit` 读取环境变量 `CORTEX_UNANCHORED_EXPLICIT`，值严格等于 `defer` 时给 `_route_fact(..., require_anchor=True)`，只作用于私聊显式笔记；未设置或取值不等于 `defer` 时保持原行为。

- **判定位置**：开头锚点解析之后、名称匹配与模型选卡之前。`leading_anchor_name` 为空（无锚点）→ 返回 `anchor_missing`；使用保留锚 `proj:general_decisions` → 返回 `anchor_reserved`（`anchor` 标 `reserved_anchor`）。两者 `target=None`，不调选卡模型、不消耗预算、不写 `scratchpad_routing` 进度，也不按名称或模型猜测目标。
- **不变部分**：合法开头锚点直达、`anchor_unknown` / `anchor_ambiguous`、来源隔离（`source_scope_group` / `source_scope_unknown`）与已过期 / 同批 `supersedes_id` 的 `superseded`、探索 / 疑问句 `exploratory` 的原有先后判断均不变；candidate 核实路径（`require_system2=False`）不经过这道闸门。
- **报告与留存**：`routing.items[].decision='pending'`，`reason` 为 `anchor_missing` 或 `anchor_reserved`，计入 `routing.summary.pending_reasons`；`skipped_explicit` 记 `kind='unrouted'` 与带 `proj:` 的中文提示（`kind='deferred'` 是另一类：属性冲突、无法解析或仅 `log` 记建议等；缺锚 / 保留锚没有合法目标，归 `unrouted`）。分拣统计请用 `routing.summary.pending_reasons` 或逐行看 `routing.items[].reason`，不要按 `skipped_explicit[].kind == 'deferred'` 筛选。草稿不写卡、不归档、不清退，仍以未固化事实被召回（有条件的兜底：更高层 `LIVING_STATE_DIRECT` / `DECISION_TEXT_MATCH` 等命中时，`SCRATCHPAD_EXPLICIT_FALLBACK` 不会出现在结果里，带项目名/别名的查询看不到该草稿）；`log`、`apply`、`dry_run` 同样只报告。

#### 同属性冲突、明确取代与可变状态暂缓（Issue #130 第三阶段 PR #136；Issue #138 PR #139）

本阶段由纯函数模块 `baize/core/fact_conflicts.py` 与整理器内的 `_FactConflictGuard` 实现，不新增表、列或接口，不调用模型判断冲突。

- **属性 / 取值解析**：`extract_claims` 对文本做 NFKC 与大小写归一，去除开头锚点与 URL，按分句解析键值对（冒号或等号）、中文表述标记（如「改为 / 设为 / 使用 / 限制」等）与英文系动词句式；`attributes_match` 把相等、或较短一方至少 2 个字符且被较长一方包含的属性视为同一属性；值相同不算冲突，值不同才算。疑问句、空值与「未知 / 无」等占位值被忽略。事实对象自带 `attribute` / `attr` 与 `value` 字段时优先读取。这是确定性规则抽取，不是语义判定真假。
- **冲突守卫**：`_FactConflictGuard` 从快照中的现役卡 `metadata.facts` 建立事实表，显式笔记与 candidate 共用同一实例；每接受一条事实就更新本轮事实表，因此同批后到的事实也会看到本批先接受的事实。模型调用仍按跨轮调度队列顺序；确认后（或合法锚点直达）进入写卡的显式事实统一按来源 `(created_at, id)` 升序执行冲突检查与接受，与最终 `metadata.facts` 和 gzip 归档排序一致。旧条目先前弃权导致队列后置也不会翻转本轮采信；仅创建时间更晚仍不构成取代证据。显式笔记整批先于 candidate 处理，candidate 仍按 `(created_at, id)` 处理；不同属性可以并存。`log` 模式的模型 `would_route` 仍对照现役卡及本批已接受写入事实报告自身冲突，但不写入守卫事实表，不参与同批采信，也不改变后续合法锚点或 candidate 的真实写卡判定。
- **明确取代证据**：新事实与现有事实同属性且取值不同时，仅当新记录带整数（非布尔）`supersedes_id`、且所有冲突旧事实的 id 都等于该 `supersedes_id` 时才通过；仅时间更晚不通过。通过后事实对象保存 `supersedes_id`，`_merge_facts` 与 `guard.accept` 从当前卡 `metadata.facts` 移除被取代旧事实；旧事实仍留在 `living_state_history` 快照和原冷归档中可追溯。重复整理同一来源不会重复追加。
- **旧草稿记录**：符合来源条件的显式笔记中，`expired_at` 非空、或被同批记录的 `supersedes_id` 指向的来源以 `superseded` 跳过，留在热表由后续清理策略处理，本次不归档也不物理删除；旧记录不进入本次折叠与归档，新记录按正常归卡与冲突规则处理。`scratchpad.py` 导出待处理行与写事务复查都包含 `supersedes_id` 列，来源行被并发改动时整组跳过。
- **保守解析**：新事实解析不出属性、但 `is_mutable_state` 判断为可变状态（可解析出取值，或命中模型 / 端口 / 配置 / 参数 / 阈值 / 上限 / 大小 / 版本 / 开关 / 地址 / 路径 / 设置 / 状态 / 限制等可变状态词），且目标卡已有可变状态事实时，以 `attribute_unparsed` 暂缓；冲突检查通过后，若目标卡已有无法解析的可变状态事实，即使新事实能解析出属性也以 `attribute_unparsed` 暂缓。`route["via"] == "anchor"` 时关闭这条保守解析（`conservative_unparsed=False`），合法锚点直达与旧不可变事实保持原行为；若锚点文本解析出同属性冲突，仍执行冲突检查。
- **可变状态时间**：candidate 路径在调 System 2 核实前、也在解析开头锚点前检查 `is_mutable_state(raw_text)`：`created_at` 缺失、类型错误或无法按 `YYYY-MM-DD HH:MM:SS` 解析时以 `invalid_created_at` 暂缓；按 UTC 自 `created_at` 起已超过 14 个整天（满 15 天起）时以 `stale` 暂缓，第 14 天仍放行。两类都不调模型、不写卡、不清退。带锚点的 candidate 也不豁免这道时间门；不受这条新增检查的是非可变 candidate 与显式笔记的合法开头锚点直达。显式笔记原有的无效时间 / 超龄检查保持不变。
- **报告与留存**：整理阶段二只在内存中判定；被暂缓的来源不改写、不归档、不清退，也不写入卡片 `metadata`。`routing.items[]` 中为 `pending`，`reason` 取 `attribute_conflict` / `attribute_unparsed` / `invalid_created_at` / `stale`，计数见 `routing.summary.pending_reasons`；显式笔记在 `skipped_explicit` 记 `kind="deferred"` 与中文原因，candidate 在 `candidates.skipped` 记原因。对暂缓项，`log` 模式与 `dry_run` 同样只报告、不写卡不归档；冲突 / 无法解析项保留本次已选出的 `target` / `via` 供排查。
- **调度进度（#138）**：显式笔记实际调用选卡模型后因 `attribute_conflict` / `attribute_unparsed` 暂缓时，正式 `log` 与 `apply` 均把原因记入 `scratchpad_routing.last_outcome`，递增 `attempts`，`last_attempt_at` 与 `next_retry_at` 同为当前时刻；跨连接持久化并参与公平队列轮转，使本轮已尝试项排到队尾。两类暂缓冷却为零、下一次整理即可重判，且不计为模型失败、不延长 6 / 12 / 24 / 48 小时失败退避；合法开头锚点直达不消耗选卡预算也不受该调度限制。未实际送模（预算未轮到、超龄 / 坏时间、来源隔离、无 System 2 等）不记调用或进度；`dry_run` 不写进度、不推进；并发来源或目录变化仍按写事务复查与调度快照保护，丢弃过期进度且不覆盖更新进度。
- **边界**：冲突暂缓不判定「旧事实错误、新事实正确」，只阻止缺少明确取代证据的自动覆盖；不改写 `current_decision`、墓碑或 `decided_as` 边，不做历史回填。来源序采信只限本轮同批可写显式事实，不扩大为跨批次自动纠错，也不因创建时间更早自动改写已落盘事实；`log` 建议不进入守卫事实表。能力已合并，但生产默认仍是 `CORTEX_FACT_ROUTING=log` 与 `CORTEX_BATCH_JUDGE` 关闭；本次不额外开放无锚点自动写卡、不开启批量判研，也不改任何生产开关。

### 2.5 Phase A 增量列（三表共有）

`scratchpad_log`、`living_states`、`graph_edges` 均新增以下可空列，迁移由 `baize/storage/migrations.py` 在 `init_db` 中自动执行，可重复执行，迁移前备份数据库文件，存量回填分批提交：

| 列 | 类型 | 说明 |
|---|---|---|
| `idempotency_key` | TEXT | 幂等键，局部唯一索引 `idx_<表>_idempotency`（仅非空时生效） |
| `valid_at` / `invalid_at` | TEXT | 事实现实生效 / 失效时点 |
| `ingested_at` / `expired_at` | TEXT | 认知入库 / 认知废弃时点 |
| `supersedes_id` | INTEGER | 被本记录推翻的旧记录 ID |
| `pinned` / `hit_count` / `last_recalled_at` | INTEGER / INTEGER / TEXT | Phase A 只建列；`hit_count`、`last_recalled_at` 自 Issue #32 起由召回路由对 `living_states` 回写，`pinned` 仍为预留 |
| `agent_id` | TEXT | 写入方归属，由服务端凭据确定 |
| `judge_status` / `retry_count` / `judge_source` | TEXT / INTEGER / TEXT | Issue #44 PR4 批量判研状态机，语义见 §2.1 |

另有 `scratchpad_log.category`、`scratchpad_log.reason`，保存 `cortex_add` 的分类与原因。`category` 同时被 candidate 行用来记录候选类型（`fact` / `decision`，Issue #56 P1-3），两种用法靠 `phase_hint`（`explicit_addition` vs `candidate`）区分，不会互相读到。`graph_edges` 已存在的 `valid_at / invalid_at / expired_at` 保持原样，迁移自动跳过。

**时间格式约定**：所有时间戳统一为 `YYYY-MM-DD HH:MM:SS`（UTC），与 SQLite `CURRENT_TIMESTAMP` 兼容。带 `T` 的 ISO 格式会破坏视图中 `valid_at <= datetime('now')` 的字符串比较，禁止使用。

**回填来源**：`scratchpad_log` 与 `graph_edges` 用 `created_at`，`living_states` 没有该列，用 `updated_at`。

### 2.6 卡片历史表 `living_state_history`（Issue #78）

每次卡片内容变化前存一份旧快照，只增不删，支撑回滚。纯新增表：写在 `schema.sql` 里，`init_db` 每次启动执行 `CREATE TABLE IF NOT EXISTS`，旧库自动补建；不改任何已有表，旧版本代码不认识它也照常运行。

| 列 | 类型 | 说明 |
|---|---|---|
| `id` | INTEGER 主键自增 | 历史条目编号，回滚时可用 `history_id` 精确指定 |
| `entity_id` | TEXT NOT NULL | 卡片实体 ID |
| `version` | INTEGER NOT NULL | 被替换前的卡片版本号 |
| `display_name` / `status` / `current_decision` | TEXT NOT NULL | 被替换前的展示名、状态、定案 |
| `metadata_json` / `tombstones_json` | TEXT | 被替换前的 metadata 与墓碑 |
| `entity_updated_at` | TIMESTAMP | 该版本在卡片上的原 `updated_at` |
| `recorded_at` | TIMESTAMP NOT NULL | 写入历史的时间（UTC） |
| `source` | TEXT NOT NULL | 取代该版本的那次改动的来源 |
| `note` | TEXT | 备注，回滚时记录回滚到的快照编号 |

索引 `idx_living_state_history_entity` 建在 `(entity_id, id)` 上。`source` 的取值：`consolidation`（夜间整理）、`api:decision`（`POST /v1/living-state/decision`）、`mcp:update_decision`（MCP）、`backfill_display_names`（黑户展示名转正）、`admin:visibility`（可见性修改，可见性没变不写）、`admin:tombstone`（管理员编辑/删除墓碑）、`seed`（`seed_initial_assets`，仅当展示名 / 定案 / metadata / 墓碑任一项与预置值不同才存）、`rollback`（回滚）。召回命中计数（`hit_count`、`last_recalled_at`）不算内容变化，不写历史。新建卡没有旧版本，不写历史。

注意：种子卡写入时版本号固定为 1，覆盖后历史里可能出现同一版本号的多条快照；按 `to_version` 回滚取的是该版本号最新的一条，需要精确指定时用 `history_id`。历史表没有保留与清理策略。读取接口 `GET /v1/living-state/{entity_id}/history`（见 §8.1）。

---

## 3. 检索与计算引擎

### 3.1 有效子图上的 PPR 能量扩散

为解决单步向量检索面对模糊词或偏置词抓瞎的问题，白泽 2.0 引入基于 Personalized PageRank 的吸引子滑落机制：

1. **种子能量注入**：将用户输入的实体词或关键词映射为拓扑图中的种子节点集 $S$，分配初始能量向量 $\mathbf{p}$；
2. **带阻尼的概率游走**：
   $$\mathbf{r}^{(k+1)} = (1 - \alpha) \mathbf{P}^T \mathbf{r}^{(k)} + \alpha \mathbf{p}$$
   其中 $\mathbf{P}$ 为有效子图 $\mathcal{G}_{active}$ 的转移概率矩阵，$\alpha$ 为重启阻尼因子（取 0.15）；
3. **物理隔离旧方案**：已推翻方案的边在 $\mathcal{G}_{active}$ 中已被切断，能量无法向失效节点扩散，能量自发汇聚到连接最密集的现役核心定案。

### 3.2 统一认知召回路由 (Phase 4 / Phase 6)

`CognitiveRecallRouter.recall(query, top_k)` 按以下顺序依次尝试，命中即返回：

| 顺序 | 路由 | 触发 | 说明 |
|---|---|---|---|
| 1 | `LIVING_STATE_DIRECT` | 查询命中活体卡的 `display_name` 或 `aliases` | 名称出现在原查询或剥离语气助词后的查询中即命中（Issue #156 起大小写不敏感）；展示名里的英文 / 数字词（≥3 位、非通用词）若在全部现役卡的展示名 / 别名中**只属于这一张卡**，也视同名称命中（例：「codex」命中 `Pirten 直连 Codex 流水线`；`AI`/`MCP` 等通用短词不生效）；反向包含（剥离后的查询是名称的子串）仅对 CJK 片段且名称长度不少于 4 时生效。可能命中多张卡，按 §3.3 打分排序后取前 `top_k`，`state` 为第一名。置信度 1.0 |
| 2 | `PPR_SPREADING` | 图谱节点 `label` 出现在查询中，得到种子节点 | 在有效子图上做 PPR 扩散，解析出现役卡时返回能量排序与 `resolved_state`；解析不出现役卡时转入下一行 `PLAN_NODE_TRACE` |
| 2b | `PLAN_NODE_TRACE` | 第 2 行的种子节点经 PPR 解析不出现役卡，且种子里有方案节点（Issue #84） | 顺着 `decided_as` 边（含已失效的）从方案节点找到所属的现役卡，返回卡片的现行定案；响应带 `seed_nodes` 与 `superseded_plan_matched`（`true` 表示有卡只能通过已失效的边追溯到，即问题里命中的是已被取代的旧方案），并合并按文本命中的其它卡与未固化的显式事实（`provisional_facts`、`source_log_ids`）。置信度 0.8。追溯不到任何卡时不在这里返回，继续走第 3 行起的兜底链 |
| 3 | `DECISION_TEXT_MATCH` | 没有任何种子节点，或种子节点既解析不出现役卡、也追溯不到所属卡时的兜底 | 用「原词 + 中文 2-gram」双通道分词，对全部现役卡打分，达到命中门槛的按 §3.3 排序后取前 `top_k`，不再首个命中即返回；命中时同步检索显式事实并作为 `provisional_facts` 融合返回（Issue #28），第 4 层的检索并非只在本层落空才执行。置信度 0.6 |
| 4 | `SCRATCHPAD_EXPLICIT_FALLBACK` | 以上都未命中 | 末级只读兜底：检索 `scratchpad_log` 中 `phase_hint='explicit_addition'` 且 `expired_at IS NULL` 的未固化记录，复用分词、转义 LIKE 通配符，按 `created_at` 倒序取 `top_k`。置信度 0.5，响应带 `provisional=True`、`authoritative=False`、`source_log_ids`、`facts` |
| 5 | `CANDIDATE_UNVERIFIED` | explicit 未命中，且库内有 token 命中的 candidate 候选行（Issue #44 PR4，红线 1） | 未核实候选的降权透出：检索 `phase_hint='candidate'` 且 `expired_at IS NULL` 的行，按命中 token 数倒序取 `min(top_k, 3)` 条；置信度 0.45，`provisional=True`、`unverified=True`，插件注入文本带「candidate·未核实」标注；慢波核实通过后改走活体卡，被否决的行已清退不再进本层 |
| 6 | `RECENT_TURNS_CONTEXT` | 以上都未命中，且窗口内有 token 命中的普通对话轮（Issue #37 / #39） | 会话短期连续性兜底：检索 `scratchpad_log` 中 `role='user'`、`phase_hint IS NULL`、`expired_at IS NULL`、`COALESCE(judge_status,'') <> 'failed'`（Issue #44：failed 毒丸不进任何召回层）、`created_at >= now - 72h`、`length(trim(raw_text)) >= 6`，且 `agent_id` 为空（未启用 token 时期的历史行）或与当前代理一致的行；查询侧先滤掉纯语气/指示/连接词（`RECENT_TURN_STOPWORDS`），并要求至少一个 ≥3 字的实义词，否则整层不触发。结果按命中 token 数倒序、再按 `created_at` 倒序取 `min(top_k, 3)` 条，每条文本裁剪到 400 字符。置信度 0.35，`provisional=True`、`authoritative=False`，带 `source_log_ids`、`facts`；严格只读 |
| 7 | `NO_MATCH` | 全部未命中 | 返回空结果，置信度 0.0 |

兜底的约束：Layer 1 活体卡始终是唯一权威，草稿事实只作为未固化窗口期的明确标注回退；草稿兜底纯只读，不进入 PPR 扩散、不修改 `scratchpad_log`；活体卡直达命中时绝不触发兜底；慢波固化之后，同一事实改由活体卡策略命中。

**方案节点追溯（Issue #84）**：夜间整理为每个定案建一个方案节点（标签就是定案文本）并给卡片连一条 `decided_as` 边，旧方案被取代后这条边失效。问题里带方案原话（旧方案或现行方案）时，召回会用节点标签选出 PPR 种子，但方案节点不是活体卡，PPR 又只在现役子图上跑，此前解析不出卡片，还因为 PPR 分支直接返回而挡住后面所有兜底层，结果为空。现在：PPR 解析出现役卡就按原样返回；否则 `_plan_trace` 只认 `decided_as` 关系、只返回 `ACTIVE` 的卡，作废节点自己的内容从不当作现行结论返回；仍然什么都没有，就走 `_fallback_chain`（文本命中、显式事实、candidate、最近对话、`NO_MATCH`），顺序与内容与原来一致。

**会话范围 `scope`（Issue #72；Issue #108 收紧为仅显式 DM）**：`recall(query, top_k, agent_id, scope=None)` 先经 `normalize_scope` 归一：只有显式 `dm`（忽略大小写与首尾空白）放行；缺失、`None`、空串、`group`、`forum` 及任何未知值一律按群聊处理。

| `scope` | 行为 |
|---|---|
| `dm`（显式） | 走上表全量流程，响应回显 `scope: "dm"` |
| 缺省 / `None` / 空串 / `group` / `forum` / 未知值 | 不读取项目卡、草稿或图谱，固定返回 `{"scope": "group", "strategy": "NO_MATCH", "confidence": 0.0, "living_states": []}` |

非 DM 范围的边界（Issue #108）：项目记忆仅对显式 DM 召回；历史 `metadata.visibility=group_ok` 标签不再授权群聊召回，不返回项目定案、`facts`、`aliases`、实体名或图谱节点，响应也不再带旧版的 `withheld_entity_ids`。群聊侧唯一的记忆注入来自常驻层的通用 `resident_rules`（`GET /v1/resident`，缺省按群聊只回 `group_ok` 规则）。方案节点追溯（Issue #84）只在显式 DM 下运行。旧版「缺省走全量 / 群聊可读 `group_ok` 项目卡」的描述已作废（Issue #108）。

**MCP 入口同样受范围控制**：`baize_recall` 走同一 router 判定；`get_living_state`、`list_active_states`、`recall_ppr` 等读取方法要求 `normalize_scope(scope) == dm`，否则返回 `None` / 空列表（`baize/server/mcp_server.py`）。`GET /v1/living-states`、`/v1/living-state/{id}` 等管理 / 运维端点只有鉴权、不带 `scope` 参数，不在会话召回路径上。


**为什么需要 RECENT_TURNS_CONTEXT 层（Issue #37）**：网关插件 `sync_turn` 每轮都写 Layer 0，但 `phase_hint` 只在 PhaseDetector 判 `decision_approved` 时才非空，而第 4 层与固化器都只认 `phase_hint IS NOT NULL`，于是普通对话永久「只写不读」：新会话开场拿不到上一轮的任务上下文，只能回翻原始会话库。第 5 层绕开 `phase_hint` 语义，按 `role` + 时间窗 + token 命中取行，只服务跨会话短期连续性，因此窗口短（72h）、条数少（≤3）、文本裁剪（400 字符）、置信度低（0.35），不会与权威记忆争夺排序。**否决的替代方案**：给普通轮次写 `phase_hint='turn'`——`phase_hint IS NOT NULL` 是固化器入队条件（`export_pending_phase_logs`），会把闲聊灌进 `living_states`。

### 3.3 活体卡打分与时效排序（Issue #32）

**分词**：`_scoring_tokens` 先剥离语气助词，再产出「原词 + 中文 2-gram 滑窗」，去重保序。例如 `飞书卡片` → `飞书卡片 / 飞书 / 书卡 / 卡片`，不需要用户手动加空格；英文与数字只保留原词。

**打分**：对每张现役卡计算

$$\text{Score} = 3\,[\text{display\_name 命中}] + 2\,[\text{alias 命中}] + 1\,[\text{current\_decision 或 facts 命中}] + 2\,N_{\text{hit}} + \max(0,\ 1 - 0.05 \times \text{days\_since\_update})$$

方括号为「任一 token 命中即记 1」，$N_{\text{hit}}$ 为命中的不同 token 个数，匹配不区分大小写。时效因子在更新 20 天后衰减到 0，不会为负。

**命中门槛（`DECISION_TEXT_MATCH`）**：至少一个原词命中，或至少两个不同的 2-gram 命中。单个 2-gram 的偶然巧合（如「方案」「飞书」中的某一对字）不足以让一张卡入选，避免通用词制造噪声。 Issue #156 收紧：通用词表补入继续 / 动手 / 去搞 / 挂进 / 放进等动作词与 ai / api / mcp / sdk / cli 等通用缩写；`_fact_evidence` 只靠两个不重叠 2-gram 放行时，要求这两个片段在查询与同一条 fact 中都连成 4 字短语（如「何时重启服务」仍可命中）。**名称 2-gram 碎片严禁放行**（Issue #44 CTO 裁决红线 3，PR #47 纠偏）：「记忆」⊂「白泽记忆」这类高频词碎片会把纯闲聊误召成卡片——全词命中由 `LIVING_STATE_DIRECT` 的 name/alias 子串匹配承担，长句召回靠注册具体别名解决（通用词别名经黑名单清洗，见 §2.2）。**注意：机制落地不等于复现句已修复**——别名数据属生产侧内容，存量卡需运维补充具体别名后才生效（Issue #44 美西复核：C 项生产收益当前为 0）。

**排序**：Score 降序；同分取 `updated_at` 新的；再同分按 `entity_id` 升序，结果确定。输出严格遵守调用方 `top_k`（小于 1 按 1 处理），每条 `living_states` 带 `score`。

**时效回写**：被返回的活体卡执行 `hit_count += 1` 与 `last_recalled_at = 当前 UTC`，不改动 `updated_at`；未命中和草稿兜底不回写。回写失败（如被锁或被触发器拒绝）时回滚并忽略，召回照常返回（Fail-open）。PPR 策略中只对最终解析出的那张卡回写。

---

## 4. 双系统协同 (Dual-System Governance)

### 4.1 System 1：SystemOne 双门神（Phase 7）

- **职责**：会话入口意图分类、瞬时相变嗅探（`approval` / `rejection` / `exploration`）；
- **协议**：向门神 POST `{model, state, questions: {should_memorize: {type: noul, ...}, category: {type: choice, criteria: {...}}}}`，请求头带 `User-Agent: Baize/Gate-v2.0 (TypeSafe-Client)`；
- **仲裁**：先问 Drex-Max；其 `noul` 得分落在模糊区间 (0.4, 0.6) 时，再交 OpenJev 复判；
- **鉴权熔断（Issue #44 PR1，PR #49）**：门神返回 401/403（永久性凭据失效）时进程内熔断该门神（`_GateBreaker`，TTL 600s），熔断期内直接跳过不再白等，到期自动恢复；熔断打 `WARNING`（logger `baize.phase_detector`），失败不再静默。5xx/超时属临时故障，不熔断；
- **Fail-open**：两道门都不可用时，降级为本地关键词规则（`_detect_local`），不阻塞写入；
- **白天判定结果默认只记日志（Issue #75）**：服务端 `CORTEX_DAY_JUDGE`（见 §6.2）决定白天 approval / rejection 能否写进正式记忆。默认 `log_only`：`/v1/scratchpad/log` 把这两种标记降为普通行（`phase_hint` 置空），原判定记入 `reason` 列（`day_judge:approval` / `day_judge:rejection`），`noul_score` 照存；普通行被最近对话层兜底召回，夜间整理不处理。只有等于 `apply` 才保留标记。candidate 不受影响（隔离通道：召回带「未核实」标注、夜间由 System 2 核实、不碰 `current_decision`），代价是核实通过的 candidate 仍会进卡片 `facts`。`cortex_add`、MEMORY.md 镜像与 MCP `baize_scratchpad_log` 不经过这个开关；
- **返回**：`detect_phase(text) -> (phase, confidence, category)`。

### 4.2 System 2：深度推理模型

- **职责**：夜间慢波合成中的抽象提炼与矛盾仲裁，通过 `OpenAICompatClient` 调用兼容 OpenAI 协议的网关；
- **边界**：DeepSeek 等推理模型只负责慢波折叠，不参与白天的 System 1 判定。

---

## 5. 承重架构加固与生产可靠性 (Phase 5 Hardening)

经过实弹穿透式红蓝军对抗审计（F1~F9），系统补齐了关键工程承重墙，兑现工业级可追责与无损保证：

### 5.1 授权批准门与防误盖章 (F2)
- **硬隔离**：`_is_authoritative(log)` 严格判定。只有 `role == "user"` 且显式标记 `phase_hint == "approval"`（且剔除探讨、反问与假设句）的记录才具备改写 `living_states` 正式定案的公章权限；
- **防纂改**：Assistant 的方案建议、假设性推演（`如果...` / `探讨` / `?` / `呢$`）一律只能沉淀为草稿或候选，严禁隐式盖章。

### 5.2 无损冷归档与 Write-Ahead 安全清退 (F1)
- **唯一性防覆盖**：归档文件命名为 `{前缀}_{毫秒时间戳}.jsonl.gz`（慢波合成前缀 `scratchpad_{日期或all}`，清洗前缀 `purged`），以排他模式创建；
- **先落盘后清退 (Write-Ahead)**：只有物理写入 gzip 并落盘校验后，才执行 `DELETE FROM scratchpad_log WHERE id IN (...)`；
- **未折叠草稿保留**：清退范围仅限**本次真正被成功折叠入活体卡的日志 ID**，未进入折叠的瞬态草稿继续留在热表等待下一轮处理，彻底杜绝数据丢失。

### 5.3 严格时态切片与图文双写同步 (F4 / F5)
- **有效子图双时态约束**：未生效的未来边（如预定生效的提案）被物理隔离在现役子图外；
- **图文双写与别名保护**：慢波睡眠折叠出新定案后，自动为项目建立 `decided_as` 现役新边，并按 `node_id` 失效旧边；`update_decision` 强制增量合并 `metadata`，永久保留 `aliases` 别名库。

---

## 6. Hermes Agent 插件与调用契约规范

### 6.1 MemoryProvider 基类契约对齐
Hermes 网关核心的 `sync_turn` 采用 `(user_content, assistant_content, *, session_id, ...)` 签名调用。`plugins/cortex/__init__.py` 必须严格拆解：
- 用户消息以 `role="user"` 写入，并由 PhaseDetector 动态嗅探打标 `approval` 或 `rejection`；
- 助手消息以 `role="assistant"` 写入，`phase_hint=None`，杜绝角色错位与死锁。

### 6.2 环境变量

| 变量 | 作用 | 未配置时 |
|---|---|---|
| `CORTEX_LLM_URL` / `CORTEX_LLM_KEY` | System 2 网关地址与令牌（需同时配置）；HTTP 服务、命令行整理入口 `python -m baize.core.consolidator`、MCP 整理工具三条入口共用 `llm_client_from_env()` 读取（Issue #83） | 定案抽取降级为规则折叠；无锚点显式笔记暂缓归卡 |
| `CORTEX_FACT_ROUTING` | 控制模型选卡结果是否进入写卡流程，不影响合法开头锚点直达（见 §2.4） | `log`，只记录建议 |
| `CORTEX_UNANCHORED_EXPLICIT` | 值为 `defer` 时，无合法开头锚点的显式笔记（含保留锚 `proj:general_decisions`）不调选卡模型直接暂缓（`anchor_missing` / `anchor_reserved`），不记调度进度，草稿可召回（见 §2.4） | 保持原行为：无锚点显式笔记按名字匹配与模型选卡规则处理 |
| `CORTEX_REASONING_MODEL` | 慢波合成使用的模型 | 默认 `cbcn/deepseek-v4.1-flash` |
| `CORTEX_SYSTEMONE_DREX_URL` / `_KEY` | Drex-Max 门神 | 跳过该门 |
| `CORTEX_SYSTEMONE_OPENJEV_URL` / `_KEY` | OpenJev 门神 | 跳过该门 |
| `CORTEX_SYSTEMONE_PROXY` | 门神请求使用的代理 | 直连 |
| `CORTEX_AGENT_TOKENS` | 凭据表，格式 `token:agent_id,token2:agent_id2` | 不校验，所有写入归属 `default` |
| `CORTEX_DAY_JUDGE` | 白天判定器结果能否写进正式记忆（Issue #75）；只有 `apply`（忽略大小写与首尾空白）放行白天 approval / rejection | 一律 `log_only`：approval / rejection 降为普通行，原判定记入 `reason` 列；`GET /health` 的 `day_judge` 字段回显当前模式 |
| `CORTEX_BATCH_JUDGE` | 夜间批量判研总开关（Issue #44 PR4）；`1`/`true`/`on` 开启 | 不跑批量判，普通行 `judge_status` 保持 NULL（与历史存量同语义）；**System 2 判相态准召经 50~100 条标注样本验证通过后才允许开启** |
| `CORTEX_ALLOW_ADMIN_SEED` | 是否放行 `POST /v1/admin/seed`（Issue #83）；`1` / `true` / `on`（忽略大小写与首尾空白）放行，每次请求时读取 | 拒绝，返回 `403`；放行后仍先过 `authenticate()` |

> 历史变量 `CORTEX_DECISION_MODEL` 自 Phase 7 起已不再使用，被 SystemOne 双门神变量取代。

**`CORTEX_AGENT_TOKENS` 启用决策（Issue #32，总监裁定：暂缓启用）**：服务仅绑定 `127.0.0.1:8768`，当前唯一写入方是 Hermes 网关，属于单机回环，不是漏洞敞口而是隔离能力未启用；此时配置只会多出两端需同步维护的 token（轮换与排障成本翻倍），收益拿不到。不存在“只记归属但不强制鉴权”的中间档，该变量非空即强制校验。

满足任一条件时必须切换为启用：
1. 接入第二个写入方（NAS 实例、第二分身或其他服务）；
2. 需要按 agent 回溯写入来源；
3. Cortex 对本机以外的地址可达，哪怕仅在局域网内。

启用时服务端设 `CORTEX_AGENT_TOKENS=<token>:<agent_id>`，插件端设 `CORTEX_TOKEN=<token>`，两端必须同时改，且先重启 Cortex 再重启网关，反向会在窗口期产生 `401`，插件 Fail-open 静默入 Outbox，不易察觉。历史 `agent_id IS NULL` 的行需按 `session_id` 回填——注意回填的动机是**隔离卫生**（NULL 行对所有代理可见），而非召回缺失：`search_recent_turns` 对 NULL 行故意放行以防记忆断层（§3.2 第 5 层），启用 token 后老记忆照常召回。token 轮换写入运维手册。

**鉴权覆盖面（PR #42）**：全部 `/v1/*` 端点统一经 `authenticate()` 凭据校验（`/health` 除外），`/v1/admin/*`、`/v1/graph/*`、`/v1/living-state/decision`、`/v1/sleep/consolidate` 等破坏性端点不再游离于凭据体系之外；未配置 `CORTEX_AGENT_TOKENS` 时全端点放行并归属 `default`，行为与既往一致。切启用当天只剩配置工作，无需再改代码。

---

## 7. 记忆外溢通道与可靠投递 (Phase A)

### 7.1 背景

Hermes 内置 `memory` 工具写入 `MEMORY.md` 有 2200 字符上限，超限时返回 `2426/2200` 这类含动态数字的报错。Agent 循环缺少同类错误熔断，字面比对无法识别为同一错误，曾出现连续 80+ 次重试、单轮耗时超 120 秒。同时客户端没有向 Cortex 主动写入的通道。

### 7.2 服务端写入接口

| 接口 | 说明 |
|---|---|
| `POST /v1/cortex/add` | 显式沉淀：`content`（≤2000 字符）、`category ∈ {fact, preference, rule, lesson}`、`reason`（≤500 字符）、可选 `supersedes_id`；`scope` 记为 `source_scope`，只有 `scope=dm` 可归卡（见 §2.4） |
| `POST /v1/scratchpad/log` | 草稿追加；携带 `idempotency_key` 时同样走幂等与长度校验 |

约束：
- **凭据**：配置 `CORTEX_AGENT_TOKENS` 后要求 `Authorization: Bearer <token>`，服务端据此确定 `agent_id`，忽略请求体里伪造的 `source`、信任等级、`agent_id` 字段；缺凭据 `401`，凭据无效 `403`；
- **幂等**：`idempotency_key` 命中已有记录返回 `200`，响应含已存 `id` 与 `deduplicated: true`；若该键已被其他 `agent_id` 占用返回 `409`；
- **状态码语义**：`413` 内容超长，`422` 内容不可接受，`401/403` 凭据问题，`409` 幂等键被其他 agent 占用，`5xx` 服务端临时故障。服务端当前不主动返回 `429`；客户端 Outbox 已按 `429` + `Retry-After` 实现遵守逻辑，供前置网关限流时使用；
- **`explicit_addition` 标记保护**：`phase_hint="explicit_addition"` 只能由 `cortex_add` 内部路径写入。`ScratchpadManager.append_log` 直接拒绝该值，`POST /v1/scratchpad/log` 返回 `422`，MCP `baize_scratchpad_log` 返回错误，防止客户端伪造显式沉淀；
- **`supersedes_id`**：同一事务内校验“目标存在、非自身、同 `agent_id`”，通过后将旧记录的 `expired_at` 置为当前时间、`invalid_at` 置为新记录的 `valid_at`，并写入一条 `superseded_by` 图谱边。不带 `supersedes_id` 时不凭空造边。

### 7.3 规范化与幂等键

`baize/core/normalization.py` 为客户端与服务端共用实现：
- 规范化：NFKC → `strip` → 连续空白折叠为单个空格；
- 幂等键：`sha256(session_id + "\x00" + normalized_content).hexdigest()[:32]`（128 位）；
- 契约夹具：`tests/fixtures/normalization_vectors.json`（golden vectors），两端由同一份夹具锁定一致。

### 7.4 客户端参考实现 `baize/client/`（纯标准库）

| 模块 | 职责 |
|---|---|
| `outbox.py` | `~/.hermes/outbox.jsonl`，每行一条信封（`idempotency_key / payload / created_at / attempts / next_retry_at`）。追加使用 `O_APPEND` 单次 `os.write`；flush 时在锁内原子 rename 为 `outbox.sending.<时间戳>` 再逐行投递；崩溃后重放遗留的 `sending` 文件。跨进程锁：POSIX 用 `fcntl.flock`，Windows 用 `msvcrt.locking` |
| `plugin.py` | `CortexClient.cortex_add(content, category, reason, supersedes_id=None)`：3 秒超时或网络异常、`5xx`、`429` 时不报错，自动入队并返回 `{"status": "queued", ...}`；`record_config_change(tool, key, before, after)`（Issue #44 E 项）：配置类工具动作**成功后**事后沉淀 `explicit_addition`（`category=rule`、`reason=config_change:<tool>`、内容含 before→after 与 UTC 时间戳），密钥类 key 名整值掩蔽、`sk-`/长 hex/长 base64 值形态兜底掩蔽，脱敏在写入前完成；`on_memory_write(action, target, content, metadata)`：`MEMORY.md` / `USER.md` 写入后把单条条目入队，标记 `origin="hermes_builtin_mirror"`，遇到 `origin="writeback"` 直接跳过以切断回环，钩子内部异常一律吞掉 |
| `breaker.py` | 错误签名归一化与熔断 |

**Outbox 错误分类**：
- `2xx`（含去重命中）：ACK；
- `400 / 413 / 422`：进入 `outbox.dead.jsonl` 死信并记 WARNING；
- `401 / 403`：不丢弃，暂停本轮投递并按退避重试；
- `429`：遵守 `Retry-After`；`5xx` 与超时：指数退避加抖动；
- 后台线程 `daemon=True`，捕获所有内部异常，不向主会话抛出。

### 7.5 错误签名归一化与熔断

签名生成按顺序做正则替换：UUID → `<UUID>`，ISO 时间戳与 epoch → `<TS>`，文件路径 → `<PATH>`，长度 ≥ 8 且含字母的十六进制串 → `<HEX>`，其余数字（含 `2426/2200`）→ `<N>`；最终签名为 `tool_name | error_class | 归一化模板`。

熔断规则：
- 同一会话、同一工具、同一签名连续失败 2 次立即触发；
- 触发后短路后续调用，合成返回：“MEMORY.md 空间不足，本轮禁止继续重试 memory 工具。请改用 cortex_add 工具将内容沉淀至白泽 Cortex 长期库。”
- 一次成功调用或新用户回合开始（`new_turn`）时复位。

### 7.6 插件端预取契约与记忆透出（Issue #27 / Issue #30）

- **Hermes MemoryProvider 契约对齐**：Hermes 核心调度层 `agent/turn_context.py` 与 `MemoryManager` 要求 `prefetch(self, query: str, *, session_id: str = "") -> str`。若返回非字符串（如 `List`），消费端执行 `.strip()` 会抛出 `AttributeError` 并被调度层 `suppress(Exception)` 静默吞噬。因此插件端将结构化提取出的记忆格式化为换行分隔自然文本（`- [source] [display_name] content`），空召回返回 `""`；
- **状态指示器透明化**：实现 `recall_status() -> Optional[RecallStatus]`，在上轮命中记忆条数 $>0$ 时返回 `RecallStatus(provider_label="baize-cortex", count=N, glyph="🧠")`，驱动前端渲染召回提示；
- **单轮注入预算（Issue #111）**：`/v1/recall` 仍返回完整候选卡，实际注入边界由仓库客户端和 Hermes 部署副本共同执行 `CORTEX_INJECT_MAX_CHARS` 字符预算（默认 4000，非法或非正值回退并告警）。第一轮按命中卡各取一条定案行，第二轮按原顺序补事实；最后一条放不下时在预算内加 `…(已截断)`，只将实际注入行计入客户端结果和 Hermes `recall_status().count`。部署副本的同语义变更由 `deploy/hermes_plugin_issue111.patch` 维护；
- **群聊安全闸门（Fail-closed，Issue #72 重写）**：旧闸靠 `session_id` 字符串判断（含 `:group:` 或以 `oc_` 开头），而网关实际传入的 session_id 形如 `YYYYMMDD_HHMMSS_xxxxxxxx`，闸从未触发，已删除。新规则：
  - **只认显式 `chat_type`**：Hermes 在 `initialize(session_id, **kwargs)` 里传入 `chat_type`（飞书适配器规范成 `dm` / `group` / `forum`）。插件按 `session_id` 在 `SessionScopes` 里登记，同一个 provider 实例服务多个会话也不会串。只有 `dm` / `p2p` / `private` / `direct` 算私聊；`group`、`forum`、空值、缺失、未知值、session_id 查不到映射，一律按群聊。
  - **会话切换**：`on_session_switch` 不带 `chat_type`。仅当切换原因是 `compression` 或 `new_session` 且新会话尚未登记时，才继承父会话的 chat_type；`resume` 等可能换到别的聊天，不继承，按群聊处理。显式传入的值优先于继承。
  - **入口即拒绝（Issue #108）**：`CortexClient.recall_scoped` 先用 `scope_from_chat_type` 判定会话范围；非显式私聊（群聊、未登记、未知 `chat_type`）不请求 `/v1/recall`，直接返回空并写 `memory gate scope=group` 日志。群聊侧唯一的记忆注入是 `resident_block`（只接受服务端回显 `scope=group` 且 `group_ok` 的通用规则，客户端再本地安全校验一遍）。服务端另外对 `/v1/recall` 的 `scope` 再归一一次，只有显式 `dm` 才走项目记忆流程（见 §3.2）。
  - **拦截日志**：每次群聊召回写一行，含 `chat_type` 原值、放行的群可见卡数量、被拦条目数与 `entity_id`，不写卡片内容。
  - **默认状态**：所有卡缺省为私人，群聊默认什么都不注入，标记哪些卡群可见是运维决策（见 §8.1 可见性端点）。
  - **线上插件**：`plugins/cortex/__init__.py` 不在本仓库，`prefetch` 里的判断与过滤已全部委托 `CortexClient.recall_scoped`，插件只负责在 `initialize` / `on_session_switch` 登记 `chat_type`。
  - **部署顺序**：先部署仓库并重启服务端，再部署线上插件。新插件依赖 `SessionScopes`，反序会 import 失败；仓库先上而服务端未重启时群聊 fail-closed、私聊不变。
  - **边界与未覆盖**：MCP 读取入口已受范围控制（`baize_recall` 走同一 router，其余读取方法要求 `scope=dm`，见 §3.2）；只有管理 / 运维端点（`GET /v1/living-states*`、`/v1/living-state/{id}` 等）依赖鉴权、不带 `scope` 参数，不面向会话注入。群聊 `sync_turn` 写入草稿流、再被批量判研或夜间整理固化的反向路径另行评估。

### 7.7 部署与归属

插件代码在本仓库 `baize/client/` 完成自闭环测试后，由 NAS / 云机部署通道同步至 Hermes 的 `plugins/cortex/`。构建、容器重启与数据库迁移的实际执行由 NAS 侧维护者负责。

---

## 8. REST 与 MCP 接口总览

### 8.1 REST（`baize/server/app.py`）

| 路径 | 方法 | 说明 |
|---|---|---|
| `/health` | GET | 健康检查；含 `day_judge` 字段，回显白天判定器当前模式（`log_only` / `apply`，Issue #75） |
| `/v1/scratchpad/log` | POST | 草稿流追加（支持幂等） |
| `/v1/cortex/add` | POST | 显式沉淀（幂等、可推翻旧记录） |
| `/v1/living-states` | GET | 列出现役活体卡 |
| `/v1/living-state/{entity_id}` | GET | 读取单张活体卡 |
| `/v1/living-state/decision` | POST | 就地更新定案并写历史（来源 `api:decision`）；`mode=replace`（缺省）自动留墓碑，`mode=append` 以空行追加且不留墓碑（Issue #97 第 2 阶段）；不写图谱 |
| `/v1/living-state/{entity_id}/history` | GET | 卡片历史快照，新的在前；`limit` 默认 50、上限 200；卡不存在 `404`（Issue #78） |
| `/v1/graph/node` · `/v1/graph/edge` · `/v1/graph/invalidate` | POST | 图谱节点、边与失效 |
| `/v1/graph/active-subgraph` | GET | 现役有效子图 |
| `/v1/recall/ppr` | POST | PPR 能量扩散 |
| `/v1/recall` | POST | 统一认知召回；可选入参 `scope`（Issue #72，Issue #108 收紧）：只有显式 `dm` 走全量并回显 `scope: "dm"`；缺省 / 空值 / 未知 / 群聊一律返回 `scope: "group"` 的 `NO_MATCH` 空结果，详见 §3.2 |
| `/v1/sleep/consolidate` | POST | 触发慢波合成；入参 `target_date`、`dry_run`（默认 `false`）。三段式，调模型期间不持全局锁（Issue #87）；真实整理走非阻塞互斥，重复触发立即返回 `status: "busy"`（HTTP 200）；`dry_run` 真跑分析与回写后整体回滚，返回 `would_archive_logs`、`would_update_states`、`changes`，不写库、不写冷归档、不占互斥；详见 §2.4 |
| `/v1/admin/backfill-display-names` | POST | 黑户展示名转正，默认 `dry_run` |
| `/v1/admin/purge-scratchpad` | POST | 草稿清洗，默认 `dry_run`；未传 `before_date` 时默认 30 天窗口；先归档再删除，过滤参数 `before_id`、`role`、`before_date`（`YYYY-MM-DD HH:MM:SS`）为 AND 关系；只豁免 DM 来源 phase/pending 行，group/未知来源到期可清；响应按来源汇总匹配数 |
| `/v1/admin/expire-scratchpad` | POST | 草稿行软删除（Issue #75）：入参 `ids`、`session_ids`、`dry_run`（默认 `true`），至少提供一个，单次最多 200 个 id、50 个会话，超限 `422`。只设置 `expired_at` 与 `invalid_at`，不改 `phase_hint`、不物理删除，重复执行幂等；响应含 `matched`、`to_expire`、`already_expired`、`ids`、`missing_ids`、`unmatched_sessions`、`sample`。先用默认 `dry_run` 核对再带 `"dry_run": false` 落库 |
| `/v1/admin/backfill-judge` | POST | 一次性存量判研回填（Issue #44 PR4）：必须显式 `after_date` / `before_date` 时间窗 + 条数上限，默认 `dry_run` 出清单，防止全量存量回填风暴 |
| `/v1/admin/living-state/visibility` | POST | 设置活体卡群聊可见性（Issue #72）：入参 `entity_id`、`visibility`（`group_ok` 或 `private`）、`dry_run`（默认 `true`）。`group_ok` 写入 `metadata.visibility`，`private` 移除该键；不改版本、定案与 `updated_at`。非法取值 `422`，卡不存在 `404`；响应含 `before`、`after`、`dry_run`。先用默认 `dry_run` 确认 `before` / `after`，再带 `"dry_run": false` 落库 |
| `/v1/admin/living-state/rollback` | POST | 把卡片回滚到历史快照：入参 `entity_id`，可选 `to_version` 或 `history_id`（二者不能同时给），`dry_run`（默认 `true`）；保留当前可见性，版本号继续递增，回滚前的状态先存一份历史；目标不存在 `404`，参数冲突 `422`（Issue #78）。响应：`entity_id`、`dry_run`、`changed`、`target`（`history_id`、`version`、`recorded_at`、`source`）、`from` / `to`（`version`、`display_name`、`current_decision`、`tombstones` 条数）、`visibility_kept`、`graph` |
| `/v1/admin/seed` | POST | 把预置示例卡重置为初始内容（覆盖前内容有变化时存一份历史快照）。**默认返回 `403`**，环境变量 `CORTEX_ALLOW_ADMIN_SEED` 为 `1` / `true` / `on`（忽略大小写与首尾空白）才放行；先过 `authenticate()`，已配置 `CORTEX_AGENT_TOKENS` 时无凭据 `401`、错凭据 `403`（Issue #83） |
| `/v1/admin/living-state/tombstones` | POST | 按 `index`（0 起始）或精确 `plan` 对墓碑执行 `delete` / `edit`；默认 `dry_run=true`，执行前存历史并递增版本；找不到卡/匹配返回 `404`，无效或歧义定位返回 `422`（Issue #97 第 2 阶段） |

全部 `/v1/*` 端点经 `authenticate()` 凭据校验（`/health` 除外）：未配置 `CORTEX_AGENT_TOKENS` 时放行并归属 `default`；配置后缺失凭据 `401`、凭据无效 `403`。PR #42 起覆盖全部端点，此前仅 `/v1/scratchpad/log`、`/v1/cortex/add`、`/v1/recall` 受保护。

### 8.2 MCP stdio 工具（`baize/server/mcp_server.py`）

`baize_get_living_state`、`baize_list_active_states`、`baize_update_decision`、`baize_scratchpad_log`、`baize_recall_ppr`、`baize_consolidate_sleep`、`baize_recall`。

`baize_consolidate_sleep` 在 `serve()` 启动的 MCP 进程里使用与 HTTP 服务相同的 System 2 配置（`llm_client_from_env()`，Issue #83）；未配置时只做规则折叠。每次调用新建 `DreamConsolidator`，不共用 HTTP 服务的整理互斥。

---

## 9. 验证套件

在仓库根目录以 Python 3.12 运行，需设置 `PYTHONPATH=.`；全量请用 pytest：`PYTHONPATH=. python -m pytest tests -q`（多数文件也可 `python tests/xxx.py` 直接执行，但个别没有 `__main__` 入口，逐文件跑不保证执行到用例）。当前共 70 个测试文件（含 Issue #64 新增的 test_issue64_judge_contracts 与 test_issue64_judge_eval），其中 Issue #78 新增 `test_issue78_tombstone_history_rollback`（14 例：缓存例子的墓碑、历史、`decided_as` 边与回滚往返，显式推翻不重复留，各写卡路径写历史并标来源，回滚保留当前可见性且不碰草稿流，回滚的错误码与鉴权，`dry_run` 逐表一致且不写冷归档，旧库自动补建历史表，旧格式墓碑照常加载），Issue #83 新增 `test_issue83_seed_guard_and_system2_entries`（开关取值大小写与空白、默认 403 且不改库、开关打开后 200、配置 token 时 401 / 403 / 200、三个整理入口在同样环境变量下拿到相同的 System 2 配置、未配置时不报错并走规则折叠），Issue #84 新增 `test_issue84_plan_node_trace`（旧方案与现行方案原话追溯到现役卡、图检索解析不出时继续走兜底层、直达与 PPR 命中不受影响、群聊视图不返回私人卡、只认 `decided_as` 与现役卡），Issue #87 新增 `test_issue87_consolidate_out_of_lock`（整理中并发召回与写入、卡片被改时不覆盖、重复触发返回 `busy`、`dry_run` 不落库、异常时锁与互斥释放、批量判研不占锁），Issue #75 新增 `test_issue75_day_judge_log_only`（开关取值、`/health` 回显、默认降级与 candidate 不受影响、`apply` 行为不变、降级行被最近对话召回且不被折叠、MCP 路径不受影响、夜间整理跳过已过期行、清理端点 dry_run / 软删除 / 幂等 / 上限 / 鉴权），Issue #72 新增 `test_issue72_group_memory_gate`（chat_type 判定矩阵、服务端群聊视图过滤、PPR 与最近对话层不外泄、网关真实 session_id 格式下的客户端矩阵、旧服务端无回显不注入、服务端异常时的客户端二次过滤、会话切换继承、可见性端点、夜间整理与 seed 后保留、事故形态重放），其中 Issue #34 新增 `test_purge_protect_phase_hints`（草稿归档默认豁免待固化记录），Issue #37 新增 `test_recent_turns_recall`（普通对话轮召回、assistant 行排除、时间窗、显式事实优先、只读、文本裁剪、未命中仍 `NO_MATCH`），Issue #39 新增 `test_recent_turns_hardening`（代理隔离、NULL 历史行、零信息量行、停用词过滤、命中数排序），Issue #32 新增 `test_recall_scoring`（分词、打分、Top-K、时效排序与命中回写）与 `test_purge_before_date`（时间窗归档与一键脚本），Issue #44 E 项新增 `test_phase_a_config_sediment`（沉淀五要素、脱敏零泄漏、None 标记、Outbox 重放、召回闭环），Issue #44 PR4 新增 `test_batch_judge_candidates`（状态机写入语义、confidence/noul 双门槛分流、切片与批次校验、重试 failed 终态、candidate 核实折叠与禁改写、开关三态、召回通道排序与未核实标注、purge 保护与回填窗口强制），Issue #44 红线 3 落地为 `test_recall_single_gram_gate`（高频词嵌卡名不放行、正文单 gram 仍拦、双 gram 不变、全词别名/全名命中走直达层）；PR #49 在 `test_phase7_systemone_gates` 补鉴权熔断用例（401 熔断后跳过重试、TTL 到期恢复、5xx 不熔断）。PR #42 新增 `test_phase_a_auth_coverage`（`/v1/*` 端点的 401/403/正确凭据三态与未配置时全放行，当前覆盖 17 项请求，含 Issue #72 的可见性端点、Issue #75 的清理端点与 Issue #78 的历史、回滚端点），并在 `test_phase7_systemone_gates` 补全角问号本地规则用例、`test_bitemporal` 补 PPR 平行边能量等价用例。其余为：`test_bitemporal`、`test_phase1_mvp` 至 `test_phase8_consolidation_closure`，Phase A 的八个 `test_phase_a_*`（迁移 / Outbox / cortex_add / 规范化 / 镜像 / 熔断 / 鉴权覆盖 / 配置沉淀），Issue #25 的 `test_explicit_addition_consolidation`（慢波固化）与 `test_explicit_addition_recall`（召回可见性），以及 Issue #27 的 `test_prefetch_contract_and_fusion`（`living_states` 契约与未固化事实融合）。
`test_issue133_routing_fair_retry` 另覆盖预算队尾、跨连接恢复、退避到期、输入变化、锚点与 scope 边界、并发冲突轮转、写入排序、dry_run 与异常回滚。
`test_issue130_phase3_conflicts`（15 例）另覆盖同属性冲突、明确取代与时间证据分离、自然语言抽取、无法解析保守暂缓、无日期 / 无效时间 / 14 与 15 天边界、log 与 dry_run、历史与重复执行、锚点 / 旧不可变事实及 candidate 路径。
`test_issue138_conflict_routing`（13 例）另覆盖两类冲突暂缓的持久公平进度与无冷却即时重判、失败退避边界、跨连接 log / apply 轮转、合法锚点绕过预算与未送模不记进度、dry_run、并发来源 / 目录复查与新进度保护、同批显式来源与时间戳顺序、log 建议隔离（合法锚点与 candidate，无论有无 `supersedes_id`）。
`test_issue141_subject_evidence`（27 例）覆盖无锚点显式事实的原始名称候选与独立主体证据双约束、零候选/模型猜卡 fail closed、正例与别名/标题、后置限定/工具/存储/引用角色、字段/冒号换行/路径、有界引文与未闭合引号、日期/时间戳大小写与前缀、有/无「的」属性冲突正例、零冷却公平进度/跨连接轮转/dry_run、失败退避保护及锚点、candidate、log 与冲突边界；并同步强化 `test_issue130_explicit_subject_routing` 的无名称候选断言。
`test_explicit_anchor_gate`（6 例）覆盖 `CORTEX_UNANCHORED_EXPLICIT=defer` 下缺锚 / 保留锚显式笔记的 `anchor_missing` / `anchor_reserved` 暂缓、`log` / `apply` / `dry_run` 不调模型不推进与草稿可召回、混合批次既有 `anchor_unknown` / `anchor_ambiguous` / `anchor_missing` 不变、来源隔离 / 已过期 / `superseded` / `exploratory` 优先级不变、candidate 核实不受影响，以及默认 / 非法值保持原行为。
