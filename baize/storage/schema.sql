-- 白泽 2.0 核心四层正交物理数据库 Schema
-- 严格基于 SQLite 3.38+ WAL 模式

PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- ============================================================================
-- Layer 0: 瞬态草稿流 (Episodic Scratchpad)
-- 承载会话期的全部未经清洗的交互与排障碎屑，微秒级无锁追加写
-- ============================================================================
CREATE TABLE IF NOT EXISTS scratchpad_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,                  -- 'user' | 'assistant' | 'system'
    raw_text TEXT NOT NULL,
    source_scope TEXT CHECK (source_scope IN ('dm', 'group') OR source_scope IS NULL),
    phase_hint TEXT,                     -- 由 System 1 (Drex-Max) 打上的相变候选标: 'approval' | 'rejection' | 'exploration'
    noul_score REAL DEFAULT 0.0,         -- 显著性得分
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_scratchpad_session ON scratchpad_log(session_id);
CREATE INDEX IF NOT EXISTS idx_scratchpad_phase ON scratchpad_log(phase_hint) WHERE phase_hint IS NOT NULL;

CREATE TABLE IF NOT EXISTS scratchpad_routing (
    log_id INTEGER PRIMARY KEY REFERENCES scratchpad_log(id) ON DELETE CASCADE,
    input_hash TEXT NOT NULL,
    attempts INTEGER NOT NULL CHECK (attempts > 0),
    last_outcome TEXT NOT NULL,
    last_attempt_at TEXT NOT NULL,
    next_retry_at TEXT NOT NULL
);

-- 草稿清退后保留上卡事实的来源及更正关系。卡片 metadata 可编辑，不作为来源凭证。
CREATE TABLE IF NOT EXISTS archived_fact_sources (
    log_id INTEGER PRIMARY KEY,
    entity_id TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    source_scope TEXT NOT NULL,
    supersedes_id INTEGER,
    idempotency_key TEXT
);
CREATE INDEX IF NOT EXISTS idx_archived_correction_key ON archived_fact_sources(idempotency_key)
    WHERE supersedes_id IS NOT NULL;

-- ============================================================================
-- Layer 1: 项目活体状态卡 (Living State Vault)
-- 系统最高优先级现役权威真理，一项目一卡，硬上限 20~30 个实体
-- ============================================================================
CREATE TABLE IF NOT EXISTS living_states (
    entity_id TEXT PRIMARY KEY,          -- 例如 'proj:glass_mold_knowledge', 'proj:10router'
    display_name TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL,                -- 'ACTIVE' | 'ARCHIVED' | 'BLOCKED'
    current_decision TEXT NOT NULL,      -- 当前唯一生效的终审定案说明
    metadata_json TEXT DEFAULT '{}',     -- 核心参数、架构依赖等结构化快照
    tombstones_json TEXT DEFAULT '[]',   -- 已被推翻作废的历史方案与否决原因 (Array of objects)
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- Issue #78: 活体卡历史 —— 每次卡片内容变化前存一份旧快照(只增不删),支撑回滚。
-- 纯新增表:旧库启动时由 CREATE TABLE IF NOT EXISTS 自动补上,不改任何已有表;旧版本代码不认识它也照常运行。
CREATE TABLE IF NOT EXISTS living_state_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id TEXT NOT NULL,
    version INTEGER NOT NULL,            -- 被替换前的卡片版本号
    display_name TEXT NOT NULL,
    status TEXT NOT NULL,
    current_decision TEXT NOT NULL,
    metadata_json TEXT DEFAULT '{}',
    tombstones_json TEXT DEFAULT '[]',
    entity_updated_at TIMESTAMP,         -- 该版本在卡片上的原 updated_at
    recorded_at TIMESTAMP NOT NULL,      -- 写入历史的 UTC 时间
    source TEXT NOT NULL,                -- 改动来源: consolidation / api:decision / mcp:update_decision / admin:visibility / seed / rollback ...
    note TEXT
);

CREATE INDEX IF NOT EXISTS idx_living_state_history_entity ON living_state_history(entity_id, id);

-- Issue #105 常驻层:每个会话开头原样注入的硬规则。纯新增表,不动已有表,不复用 pinned 字段。
-- scope: dm 仅私聊注入;group_ok 群聊也注入(写入时校验不含 IP/路径/凭据,USER.md 来源不得标 group_ok)。
-- status: active / retired(软删除,不物理删除)。时间戳统一 'YYYY-MM-DD HH:MM:SS' UTC。
CREATE TABLE IF NOT EXISTS resident_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT 'dm' CHECK (scope IN ('dm', 'group_ok')),
    priority TEXT NOT NULL DEFAULT 'normal' CHECK (priority IN ('hard', 'normal', 'low')),
    source TEXT,
    moved_from TEXT,
    batch_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'retired'))
);

CREATE INDEX IF NOT EXISTS idx_resident_rules_active ON resident_rules(status, scope);

-- 每次增/改/删写一行:action=create 时旧值列为空,update/retire 存改动前的完整旧值
CREATE TABLE IF NOT EXISTS resident_rule_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rule_id INTEGER NOT NULL,
    action TEXT NOT NULL,                -- create / update / retire
    text TEXT,
    scope TEXT,
    priority TEXT,
    source TEXT,
    moved_from TEXT,
    batch_id TEXT,
    status TEXT,
    rule_updated_at TEXT,                -- 旧值在规则上的原 updated_at
    recorded_at TEXT NOT NULL,
    note TEXT
);

CREATE INDEX IF NOT EXISTS idx_resident_rule_history_rule ON resident_rule_history(rule_id, id);

-- Issue #105 PR2 外迁运行记录:每次外迁(含 dry_run、不到触发线的空跑)一行。纯新增表,不动已有表。
-- status: running(运行标记,started_at 超过 30 分钟视为僵死可接管)/ done / dry_run / skipped / failed / abandoned / rolled_back
-- report_json 存逐条去向、跳过原因、备份路径等(含条目原文,仅管理接口可读)。时间戳统一 'YYYY-MM-DD HH:MM:SS' UTC。
CREATE TABLE IF NOT EXISTS memory_migration_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL UNIQUE,
    trigger_source TEXT NOT NULL,
    file TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    chars_before INTEGER,
    chars_after INTEGER,
    limit_chars INTEGER,
    backup_path TEXT,
    source_signature TEXT,
    report_json TEXT NOT NULL DEFAULT '{}',
    rolled_back_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_memory_migration_runs_file ON memory_migration_runs(file, id);

-- ============================================================================
-- Layer 2: 双时态实体拓扑图 (Bi-temporal Graph)
-- 实体节点与带有现实有效时态、系统认知时态的有向加权关系网
-- ============================================================================
CREATE TABLE IF NOT EXISTS graph_nodes (
    node_id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    node_type TEXT NOT NULL,             -- 'project' | 'concept' | 'tech_stack' | 'rule'
    properties_json TEXT DEFAULT '{}',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS graph_edges (
    edge_id INTEGER PRIMARY KEY AUTOINCREMENT,
    src_id TEXT NOT NULL,
    dst_id TEXT NOT NULL,
    rel_type TEXT NOT NULL,              -- 'depends_on' | 'decided_as' | 'superseded_by' | 'belongs_to'
    weight REAL DEFAULT 1.0,
    valid_at TIMESTAMP NOT NULL,         -- 事实在现实中的生效时间
    invalid_at TIMESTAMP,                -- 事实在现实中的失效时间 (NULL 代表当前现役)
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    expired_at TIMESTAMP,
    FOREIGN KEY(src_id) REFERENCES graph_nodes(node_id) ON DELETE CASCADE,
    FOREIGN KEY(dst_id) REFERENCES graph_nodes(node_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_edges_active ON graph_edges(src_id, dst_id) WHERE invalid_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_edges_temporal ON graph_edges(valid_at, invalid_at);

-- 核心现役有效子图视图 (Active Subgraph View)
-- PPR 能量游走引擎严格只对本视图进行遍历，彻底屏蔽已作废历史边
DROP VIEW IF EXISTS v_active_graph_edges;
CREATE VIEW v_active_graph_edges AS
SELECT edge_id, src_id, dst_id, rel_type, weight, valid_at
FROM graph_edges
WHERE invalid_at IS NULL AND valid_at <= datetime('now');
