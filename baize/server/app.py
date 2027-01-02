"""白泽·Cortex 统一 FastAPI 入口

启动: uvicorn baize.server.app:create_app --factory
"""
import hmac
import logging
import os
import sqlite3
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, StrictInt

from baize.core.consolidator import DreamConsolidator, RelocateError, _anchor_names, _FactConflictGuard, _merge_facts
from baize.core.card_directory import build_directory
from baize.core.fact_router import (
    anchor_map_of, leading_anchor_name, resolve_anchor, routing_policy, routing_policy_summary,
)
from baize.client.plugin import MIRROR_ORIGIN, WRITE_FAILED_ORIGIN
from baize.core.living_state import LivingStateManager
from baize.core.memory_migrator import FILES as MEMORY_FILES
from baize.core.memory_migrator import MemoryMigrator, USER_FILE, recent_runs, user_profile_anchor
from baize.core.normalization import idempotency_key as make_idempotency_key
from baize.core.normalization import normalize_content
from baize.core.resident import ResidentError, ResidentManager
from baize.core.supersession import supersede
from baize.core.scratchpad import (
    CANDIDATE_DECISION, CANDIDATE_FACT, CANDIDATE_HINT, EXPLICIT_HINT, ScratchpadManager,
    day_judge_mode, screen_day_hint, validate_timestamp,
)
from baize.core.temporal_graph import BiTemporalGraphManager
from baize.core.seeds import seed_initial_assets
from baize.core.visibility import (
    SCOPE_DM, SCOPE_GROUP, VISIBILITY_GROUP_OK, VISIBILITY_PRIVATE, normalize_scope, visibility_of,
)
from baize.intelligence.phase_detector import llm_client_from_env
from baize.intelligence.ppr_engine import PPREngine
from baize.intelligence.recall_router import CognitiveRecallRouter
from baize.storage.db import init_db

VERSION = "2.0.0-alpha"

CATEGORIES = {"fact", "preference", "rule", "lesson"}
CANDIDATE_CATEGORIES = {CANDIDATE_FACT, CANDIDATE_DECISION}
MAX_CONTENT = 2000
MAX_REASON = 500
DEFAULT_AGENT = "default"
MAX_EXPIRE_IDS = 200
MAX_EXPIRE_SESSIONS = 50
logger = logging.getLogger(__name__)


def _load_agent_tokens() -> Dict[str, str]:
    tokens: Dict[str, str] = {}
    for pair in os.environ.get("CORTEX_AGENT_TOKENS", "").split(","):
        token, sep, agent = pair.strip().partition(":")
        if sep and token and agent:
            tokens[token] = agent
    return tokens


def admin_seed_allowed() -> bool:
    """Issue #83:seed 会覆盖预置卡的现有内容,默认拒绝;只有显式开关为 1/true/on(忽略大小写与空白)才放行。"""
    return os.environ.get("CORTEX_ALLOW_ADMIN_SEED", "").strip().lower() in ("1", "true", "on")


def _graph_time() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _explicit_anchor_route(living: LivingStateManager, fact: Dict[str, Any], scope: Optional[str] = None):
    """Resolve only DM anchors; other or unknown sources remain queued."""
    if scope != SCOPE_DM:
        return ("source_scope_group" if scope == SCOPE_GROUP else "source_scope_unknown"), None
    states = {state["entity_id"]: state for state in living.list_active_states()}
    anchor_map = anchor_map_of((entity_id, _anchor_names(state)) for entity_id, state in states.items())
    name = leading_anchor_name(fact["text"])
    if name is None:
        return "no_anchor", None
    status, entity_id = resolve_anchor(name, anchor_map)
    if entity_id is not None:
        guard = _FactConflictGuard([states[entity_id]])
        reason = guard.check(entity_id, fact, conservative_unparsed=False)
        if reason:
            return reason, None
    return status, entity_id


class ScratchpadLogIn(BaseModel):
    session_id: str
    role: str
    raw_text: str
    phase_hint: Optional[str] = None
    noul_score: float = 0.0
    idempotency_key: Optional[str] = None
    category: Optional[str] = None
    scope: Optional[Literal["dm", "group"]] = None


class CortexAddIn(BaseModel):
    session_id: str
    content: str
    category: str
    reason: str = ""
    idempotency_key: Optional[str] = None
    supersedes_id: Optional[int] = None
    origin: Optional[str] = None
    moved_from: Optional[str] = None
    scope: Optional[Literal["dm", "group"]] = None


class DecisionIn(BaseModel):
    entity_id: str
    display_name: str
    new_decision: str
    superseded_plan: Optional[str] = None
    killed_reason: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None
    mode: Literal["replace", "append"] = "replace"


class PPRIn(BaseModel):
    seed_nodes: Dict[str, float]
    scope: Optional[str] = None


class GraphNodeIn(BaseModel):
    node_id: str
    label: str
    node_type: str
    properties: Optional[Dict[str, Any]] = None


class GraphEdgeIn(BaseModel):
    src_id: str
    dst_id: str
    rel_type: str
    valid_at: str
    weight: float = 1.0
    invalid_at: Optional[str] = None


class GraphInvalidateIn(BaseModel):
    src_id: str
    dst_id: str
    rel_type: str
    invalid_at: str


class SleepIn(BaseModel):
    target_date: Optional[str] = None
    dry_run: bool = False


class RecallIn(BaseModel):
    query: str
    top_k: int = 5
    scope: Optional[str] = None


class RollbackIn(BaseModel):
    entity_id: str
    to_version: Optional[int] = None
    history_id: Optional[int] = None
    dry_run: bool = True


class TombstoneIn(BaseModel):
    entity_id: str
    action: Literal["delete", "edit"]
    index: Optional[StrictInt] = None
    plan: Optional[str] = None
    new_plan: Optional[str] = None
    dry_run: bool = True


class MoveIn(BaseModel):
    fact_id: StrictInt
    target: Optional[str] = None


class RelocateIn(BaseModel):
    source_entity: str
    moves: Optional[List[MoveIn]] = None
    dry_run: bool = True


class ExpireIn(BaseModel):
    ids: List[int] = []
    session_ids: List[str] = []
    dry_run: bool = True


class VisibilityIn(BaseModel):
    entity_id: str
    visibility: str
    dry_run: bool = True


class PurgeIn(BaseModel):
    before_id: Optional[int] = None
    role: Optional[str] = None
    before_date: Optional[str] = None
    include_pending_phase: bool = False
    dry_run: bool = True


class ResidentCreateIn(BaseModel):
    text: str
    scope: str = "dm"
    priority: str = "normal"
    source: Optional[str] = None
    moved_from: Optional[str] = None
    batch_id: Optional[str] = None
    dry_run: bool = False


class ResidentUpdateIn(BaseModel):
    text: Optional[str] = None
    scope: Optional[str] = None
    priority: Optional[str] = None
    source: Optional[str] = None
    moved_from: Optional[str] = None
    batch_id: Optional[str] = None
    dry_run: bool = False


class MigrationRollbackIn(BaseModel):
    batch_id: str
    dry_run: bool = True


class BackfillIn(BaseModel):
    dry_run: bool = True


class JudgeBackfillIn(BaseModel):
    after_date: Optional[str] = None
    before_date: Optional[str] = None
    limit: int = 500
    dry_run: bool = True


class ScratchpadScopeBackfillIn(BaseModel):
    ids: List[StrictInt]
    scope: Literal["dm"]
    dry_run: bool = True


def create_app(db_path: str = "baize.db", archive_dir: str = "cold_archive") -> FastAPI:
    lock = threading.Lock()
    ppr = PPREngine()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        conn = init_db(db_path)
        app.state.conn = conn
        app.state.agent_tokens = _load_agent_tokens()
        app.state.scratchpad = ScratchpadManager(conn)
        app.state.living = LivingStateManager(conn)
        app.state.graph = BiTemporalGraphManager(conn)
        app.state.consolidator = DreamConsolidator(conn, archive_dir=archive_dir, llm_client=llm_client_from_env())
        app.state.router = CognitiveRecallRouter(conn, ppr)
        app.state.resident = ResidentManager(conn)
        app.state.migrator = (
            None if db_path == ":memory:" else MemoryMigrator(db_path, app.state.consolidator.llm_client)
        )
        try:
            logging.getLogger("uvicorn.error").info("Cortex %s", routing_policy_summary())
            yield
        finally:
            conn.close()

    app = FastAPI(title="白泽·Cortex", version=VERSION, lifespan=lifespan)

    @app.exception_handler(ResidentError)
    async def resident_error_handler(request: Request, exc: ResidentError):
        return JSONResponse(status_code=exc.status, content={"detail": exc.detail, "reasons": exc.reasons})

    @app.get("/health")
    def health():
        with lock:
            app.state.conn.execute("SELECT 1").fetchone()
        return {
            "status": "ok",
            "recall_policy": "explicit-dm-only-v1",
            "routing_policy": routing_policy(),
            "version": VERSION,
            "day_judge": day_judge_mode(),
            "modules": {
                "storage": "ready",
                "scratchpad": "ready",
                "living_state": "ready",
                "graph": "ready",
                "ppr": "ready",
            },
        }

    def authenticate(request: Request) -> Optional[str]:
        tokens = app.state.agent_tokens
        if not tokens:
            return DEFAULT_AGENT
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            raise HTTPException(status_code=401, detail="缺少凭据", headers={"WWW-Authenticate": "Bearer"})
        for known, agent in tokens.items():
            if hmac.compare_digest(known.encode("utf-8"), token.encode("utf-8")):
                return agent
        raise HTTPException(status_code=403, detail="凭据无效")

    def touch_migration(trigger: str) -> None:
        """Issue #105 PR2:顺手量一次记忆文件字数,超线就交给后台线程;任何异常都不影响本次请求。"""
        migrator = getattr(app.state, "migrator", None)
        if migrator is None:
            return
        try:
            migrator.on_request(trigger)
        except Exception:
            pass

    def touch_after_add(origin: Optional[str]) -> None:
        if origin == MIRROR_ORIGIN:
            touch_migration("on_memory_write")
        elif origin == WRITE_FAILED_ORIGIN:
            touch_migration("write_failed")

    def deduplicated(existing, agent_id: Optional[str]) -> Dict[str, Any]:
        if (existing[1] or DEFAULT_AGENT) != agent_id:
            raise HTTPException(status_code=409, detail="幂等键已被其他 agent 占用")
        return {"id": existing[0], "deduplicated": True}

    @app.post("/v1/scratchpad/log")
    def scratchpad_log(body: ScratchpadLogIn, request: Request):
        agent_id = authenticate(request)
        if body.phase_hint == EXPLICIT_HINT:
            raise HTTPException(status_code=422, detail="phase_hint=explicit_addition 仅限 /v1/cortex/add 内部使用")
        # Issue #56 P2-5:此处 category 只承载 candidate 的来源类型,与 cortex_add 的分类同列,不放开其他组合
        if body.category is not None and (
            body.phase_hint != CANDIDATE_HINT or body.category not in CANDIDATE_CATEGORIES
        ):
            raise HTTPException(
                status_code=422,
                detail=f"category 仅限 phase_hint=candidate 时取 {sorted(CANDIDATE_CATEGORIES)} 之一",
            )
        if body.idempotency_key:
            if not body.raw_text.strip():
                raise HTTPException(status_code=422, detail="content 不能为空")
            if len(body.raw_text) > MAX_CONTENT:
                raise HTTPException(status_code=413, detail=f"content 超过 {MAX_CONTENT} 字符")
        with lock:
            if body.idempotency_key:
                existing = app.state.scratchpad.find_by_idempotency_key(body.idempotency_key)
                if existing:
                    return deduplicated(existing, agent_id)
            # Issue #75:白天判定器默认只记日志,approval/rejection 降为普通行,原判定写入 reason 列
            phase_hint, reason = screen_day_hint(body.phase_hint)
            try:
                log_id = app.state.scratchpad.append_log(
                    body.session_id, body.role, body.raw_text, phase_hint, body.noul_score,
                    idempotency_key=body.idempotency_key, agent_id=agent_id, category=body.category,
                    reason=reason,
                    source_scope=body.scope,
                )
            except sqlite3.IntegrityError:
                app.state.conn.rollback()
                existing = app.state.scratchpad.find_by_idempotency_key(body.idempotency_key or "")
                if existing:
                    return deduplicated(existing, agent_id)
                raise
        touch_migration("sync_turn")
        return {"id": log_id}

    @app.post("/v1/cortex/add")
    def cortex_add(body: CortexAddIn, request: Request):
        agent_id = authenticate(request)
        if len(body.content) > MAX_CONTENT:
            raise HTTPException(status_code=413, detail=f"content 超过 {MAX_CONTENT} 字符")
        content = normalize_content(body.content)
        if not content:
            raise HTTPException(status_code=422, detail="content 不能为空")
        if body.category not in CATEGORIES:
            raise HTTPException(status_code=422, detail=f"category 必须是 {sorted(CATEGORIES)} 之一")
        if len(body.reason) > MAX_REASON:
            raise HTTPException(status_code=422, detail=f"reason 超过 {MAX_REASON} 字符")
        key = make_idempotency_key(body.session_id, content)
        if body.idempotency_key and body.idempotency_key != key:
            raise HTTPException(status_code=422, detail="idempotency_key 与规范化结果不一致")

        failed_write = body.origin == WRITE_FAILED_ORIGIN
        reason, stored, raw_content = body.reason, content, content
        if failed_write:
            if body.moved_from not in MEMORY_FILES:
                raise HTTPException(status_code=422, detail=f"moved_from 必须是 {list(MEMORY_FILES)} 之一")
            reason = f"moved_from={body.moved_from};write_failed"
            raw_content = body.content.strip()
            stored = raw_content

        conn = app.state.conn

        def find_existing():
            if body.supersedes_id is None:
                return app.state.scratchpad.find_by_idempotency_key(key)
            return conn.execute(
                "SELECT id, agent_id, supersedes_id, source_scope FROM scratchpad_log WHERE idempotency_key = ? "
                "UNION ALL SELECT log_id, agent_id, supersedes_id, source_scope FROM archived_fact_sources "
                "WHERE idempotency_key = ? AND supersedes_id IS NOT NULL LIMIT 1",
                (key, key),
            ).fetchone()

        def replay(existing):
            result = deduplicated(existing, agent_id)
            # 幂等键只含会话和正文，不能让更换目标或来源的请求冒充重试。
            if body.supersedes_id is not None:
                if body.scope != SCOPE_DM or existing[3] != SCOPE_DM:
                    raise HTTPException(status_code=422, detail="更正记录的 source_scope 必须为 dm")
                if existing[2] != body.supersedes_id:
                    raise HTTPException(status_code=422, detail="幂等键对应的 supersedes_id 不一致")
            route_status, route_target = _explicit_anchor_route(
                app.state.living, {"id": existing[0], "text": stored}, body.scope,
            )
            return {
                **result, "idempotency_key": key, "routed_to": route_target,
                "queued": route_target is None, "route_status": route_status,
            }

        with lock:
            if failed_write and body.moved_from == USER_FILE:
                anchor, _ = user_profile_anchor(conn)
                stored = f"{anchor} {raw_content}" if anchor else raw_content
            existing = find_existing()
            if existing:
                result = replay(existing)
                touch_after_add(body.origin)
                return result
            if failed_write:
                same = conn.execute(
                    "SELECT id, agent_id, supersedes_id, source_scope FROM scratchpad_log WHERE phase_hint = 'explicit_addition' "
                    "AND expired_at IS NULL AND reason = ? AND raw_text IN (?, ?) ORDER BY id LIMIT 1",
                    (reason, raw_content, stored),
                ).fetchone()
                if same:
                    result = replay(same)
                    touch_after_add(body.origin)
                    return result
            try:
                new_id = app.state.scratchpad.add_explicit(
                    body.session_id, stored, body.category, reason, key, agent_id,
                    commit=False, source_scope=body.scope,
                )
                fact = {"id": new_id, "text": stored, "category": body.category, "reason": reason}
                if body.supersedes_id is not None:
                    fact["supersedes_id"] = body.supersedes_id
                route_status, route_target = _explicit_anchor_route(app.state.living, fact, body.scope)
                if body.supersedes_id is not None:
                    supersede(
                        conn, "scratchpad_log", new_id, body.supersedes_id,
                        commit=False, target_entity_id=route_target,
                    )
                if route_target is not None:
                    current = app.state.living.get_state(route_target)
                    fact["created_at"] = conn.execute(
                        "SELECT created_at FROM scratchpad_log WHERE id = ?", (new_id,)
                    ).fetchone()[0]
                    facts = _merge_facts(current, [fact])
                    app.state.living.update_decision(
                        route_target,
                        current["display_name"],
                        current["current_decision"],
                        metadata={"facts": facts},
                        commit=False,
                        source="api:cortex_add",
                        source_log_ids=[new_id],
                    )
                if body.supersedes_id is not None:
                    old_node, new_node = f"mem:{body.supersedes_id}", f"mem:{new_id}"
                    app.state.graph.upsert_node(old_node, old_node, "concept", commit=False)
                    app.state.graph.upsert_node(new_node, new_node, "concept", commit=False)
                    app.state.graph.add_edge(
                        old_node, new_node, "superseded_by", valid_at=_graph_time(), commit=False
                    )
                conn.commit()
            except ValueError as exc:
                conn.rollback()
                raise HTTPException(status_code=422, detail=str(exc))
            except sqlite3.IntegrityError:
                conn.rollback()
                existing = find_existing()
                if existing:
                    return replay(existing)
                raise
            except Exception:
                conn.rollback()
                raise
        touch_after_add(body.origin)
        return {
            "id": new_id,
            "deduplicated": False,
            "idempotency_key": key,
            "routed_to": route_target,
            "queued": route_target is None,
            "route_status": route_status,
        }

    @app.get("/v1/living-states")
    def list_living_states(request: Request):
        authenticate(request)
        with lock:
            return app.state.living.list_active_states()

    @app.get("/v1/living-states/directory")
    def living_state_directory(request: Request, scope: Optional[str] = None):
        """Return only safe anchor metadata for active project cards."""
        authenticate(request)
        with lock:
            return build_directory(app.state.living.list_active_states(), scope)

    @app.get("/v1/living-state/{entity_id}")
    def get_living_state(entity_id: str, request: Request):
        authenticate(request)
        with lock:
            state = app.state.living.get_state(entity_id)
        if state is None:
            raise HTTPException(status_code=404, detail="living state not found")
        return state

    @app.post("/v1/living-state/decision")
    def post_decision(body: DecisionIn, request: Request):
        authenticate(request)
        with lock:
            return app.state.living.update_decision(
                body.entity_id,
                body.display_name,
                body.new_decision,
                body.superseded_plan,
                body.killed_reason,
                body.metadata,
                source="api:decision",
                mode=body.mode,
            )

    @app.get("/v1/living-state/{entity_id}/history")
    def living_state_history(entity_id: str, request: Request, limit: int = 50):
        authenticate(request)
        with lock:
            if app.state.living.get_state(entity_id) is None:
                raise HTTPException(status_code=404, detail="living state not found")
            return {"entity_id": entity_id, "history": app.state.living.history(entity_id, min(max(limit, 1), 200))}

    @app.get("/v1/resident")
    def resident_render(request: Request, scope: Optional[str] = None):
        """常驻层注入文本:scope=dm 返回全部规则,其余(含缺省、认不出的值)一律按群聊只返回 group_ok。"""
        authenticate(request)
        with lock:
            return app.state.resident.render(scope)

    @app.get("/v1/resident/rules")
    def resident_list(request: Request, include_retired: bool = False):
        authenticate(request)
        with lock:
            return {"rules": app.state.resident.list(include_retired=include_retired)}

    @app.get("/v1/resident/rules/{rule_id}")
    def resident_get(rule_id: int, request: Request):
        authenticate(request)
        with lock:
            rule = app.state.resident.get(rule_id)
        if rule is None:
            raise HTTPException(status_code=404, detail="resident rule not found")
        return rule

    @app.get("/v1/resident/rules/{rule_id}/history")
    def resident_history(rule_id: int, request: Request):
        authenticate(request)
        with lock:
            if app.state.resident.get(rule_id) is None:
                raise HTTPException(status_code=404, detail="resident rule not found")
            return {"history": app.state.resident.history(rule_id)}

    @app.post("/v1/resident/rules")
    def resident_create(body: ResidentCreateIn, request: Request):
        agent_id = authenticate(request)
        with lock:
            return app.state.resident.create(
                body.text, body.scope, body.priority, body.source, body.moved_from, body.batch_id,
                dry_run=body.dry_run, actor=f"api:{agent_id}",
            )

    @app.patch("/v1/resident/rules/{rule_id}")
    def resident_update(rule_id: int, body: ResidentUpdateIn, request: Request):
        agent_id = authenticate(request)
        changes = body.model_dump(exclude_unset=True)
        changes.pop("dry_run", None)
        for required in ("text", "scope", "priority"):
            if required in changes and changes[required] is None:
                raise HTTPException(status_code=422, detail=f"{required} 不能为 null")
        with lock:
            return app.state.resident.update(rule_id, dry_run=body.dry_run, actor=f"api:{agent_id}", **changes)

    @app.delete("/v1/resident/rules/{rule_id}")
    def resident_retire(rule_id: int, request: Request, dry_run: bool = False):
        agent_id = authenticate(request)
        with lock:
            return app.state.resident.retire(rule_id, dry_run=dry_run, actor=f"api:{agent_id}")

    @app.post("/v1/graph/node")
    def graph_node(body: GraphNodeIn, request: Request):
        authenticate(request)
        with lock:
            app.state.graph.upsert_node(body.node_id, body.label, body.node_type, body.properties)
        return {"node_id": body.node_id}

    @app.post("/v1/graph/edge")
    def graph_edge(body: GraphEdgeIn, request: Request):
        authenticate(request)
        with lock:
            try:
                app.state.graph.add_edge(
                    body.src_id, body.dst_id, body.rel_type, body.valid_at, body.weight, body.invalid_at
                )
            except sqlite3.IntegrityError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
        return {"status": "created"}

    @app.post("/v1/graph/invalidate")
    def graph_invalidate(body: GraphInvalidateIn, request: Request):
        authenticate(request)
        with lock:
            app.state.graph.invalidate_edge(body.src_id, body.dst_id, body.rel_type, body.invalid_at)
        return {"status": "invalidated"}

    @app.get("/v1/graph/active-subgraph")
    def active_subgraph(request: Request):
        authenticate(request)
        with lock:
            edges = app.state.graph.get_active_subgraph()
        return {"edges": [{"src_id": s, "dst_id": d, "weight": w} for s, d, w in edges]}

    @app.post("/v1/recall/ppr")
    def recall_ppr(body: PPRIn, request: Request):
        authenticate(request)
        if normalize_scope(body.scope) != SCOPE_DM:
            return {"scope": "group", "ranking": []}
        with lock:
            edges = app.state.graph.get_active_subgraph()
        energy = ppr.run_ppr(edges, body.seed_nodes)
        return {"ranking": [{"node_id": node, "energy": score} for node, score in energy.items()]}

    @app.post("/v1/sleep/consolidate")
    def sleep_consolidate(body: SleepIn, request: Request):
        authenticate(request)
        # Issue #87:不再整段持有全局锁;整理自己只在读写数据库时短暂拿锁,调模型时不拿
        return app.state.consolidator.run_consolidation(body.target_date, dry_run=body.dry_run, lock=lock)

    @app.post("/v1/recall")
    def recall(body: RecallIn, request: Request):
        # Issue #39:读路径与写路径使用同一个 agent 身份,否则跨代理召回没有隔离依据。
        agent_id = authenticate(request)
        with lock:
            result = app.state.router.recall(body.query, body.top_k, agent_id=agent_id, scope=body.scope)
        if normalize_scope(body.scope) == SCOPE_DM:
            touch_migration("recall")
        return result

    @app.post("/v1/admin/backfill-display-names")
    def admin_backfill(body: BackfillIn, request: Request):
        authenticate(request)
        with lock:
            return app.state.consolidator.backfill_display_names(body.dry_run)

    @app.post("/v1/admin/purge-scratchpad")
    def admin_purge(body: PurgeIn, request: Request):
        authenticate(request)
        try:
            before_date = validate_timestamp(body.before_date) if body.before_date is not None else None
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        with lock:
            return app.state.consolidator.purge_scratchpad(
                body.before_id, body.role, body.dry_run, before_date=before_date,
                include_pending_phase=body.include_pending_phase,
            )

    @app.post("/v1/admin/backfill-judge")
    def admin_backfill_judge(body: JudgeBackfillIn, request: Request):
        authenticate(request)
        try:
            after_date = validate_timestamp(body.after_date) if body.after_date is not None else None
            before_date = validate_timestamp(body.before_date) if body.before_date is not None else None
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        with lock:
            try:
                return app.state.scratchpad.backfill_judge(
                    after_date, before_date, max(1, body.limit), body.dry_run
                )
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc))

    @app.get("/v1/admin/scratchpad/scope-stats")
    def admin_scratchpad_scope_stats(request: Request):
        authenticate(request)
        with lock:
            rows = app.state.conn.execute(
                """
                SELECT source_scope,
                       CASE
                           WHEN phase_hint IS NULL THEN NULL
                           WHEN phase_hint IN ('approval', 'explicit_addition', 'candidate') THEN phase_hint
                           ELSE 'other'
                       END AS phase_bucket,
                       CASE
                           WHEN CAST(julianday('now') - julianday(created_at) AS INTEGER) <= 7 THEN 'le_7_days'
                           WHEN CAST(julianday('now') - julianday(created_at) AS INTEGER) <= 30 THEN '8_30_days'
                           ELSE 'over_30_days'
                       END AS age_bucket,
                       COUNT(*) AS row_count
                FROM scratchpad_log
                GROUP BY source_scope, phase_bucket, age_bucket
                """
            ).fetchall()
            totals = app.state.conn.execute(
                """
                SELECT COUNT(*) AS total_count,
                       COALESCE(SUM(CASE
                           WHEN source_scope = 'dm' AND NULLIF(TRIM(phase_hint), '') IS NOT NULL THEN 1
                           ELSE 0
                       END), 0) AS promotable_count,
                       COALESCE(SUM(CASE
                           WHEN (source_scope IS NULL OR source_scope = 'group')
                                AND NULLIF(TRIM(phase_hint), '') IS NOT NULL THEN 1
                           ELSE 0
                       END), 0) AS isolated_count
                FROM scratchpad_log
                """
            ).fetchone()

        counts = {
            (scope, phase, age): count
            for scope, phase, age, count in rows
        }
        scopes = ("dm", "group", None)
        phases = (None, "approval", "explicit_addition", "candidate", "other")
        ages = ("le_7_days", "8_30_days", "over_30_days")
        buckets = [
            {
                "source_scope": scope,
                "phase_hint": phase,
                "age_bucket": age,
                "count": counts.get((scope, phase, age), 0),
            }
            for scope in scopes
            for phase in phases
            for age in ages
        ]
        return {
            "total_count": totals[0],
            "promotable_count": totals[1],
            "isolated_count": totals[2],
            "isolated_definition": "group 或未知来源且 phase_hint 非空的行",
            "buckets": buckets,
        }

    @app.get("/v1/admin/scratchpad/scope-review")
    def admin_scratchpad_scope_review(
        request: Request,
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ):
        authenticate(request)
        with lock:
            total = app.state.conn.execute(
                "SELECT COUNT(*) FROM scratchpad_log "
                "WHERE source_scope IS NULL AND phase_hint IS NOT NULL"
            ).fetchone()[0]
            rows = app.state.conn.execute(
                """
                SELECT id, created_at, phase_hint, category, reason, substr(raw_text, 1, 200)
                FROM scratchpad_log
                WHERE source_scope IS NULL AND phase_hint IS NOT NULL
                ORDER BY id ASC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
        return {
            "total_count": total,
            "limit": limit,
            "offset": offset,
            "items": [
                {
                    "id": row[0],
                    "created_at": row[1],
                    "phase_hint": row[2],
                    "category": row[3],
                    "reason": row[4],
                    "preview": row[5],
                }
                for row in rows
            ],
        }

    @app.post("/v1/admin/scratchpad/scope-backfill")
    def admin_scratchpad_scope_backfill(body: ScratchpadScopeBackfillIn, request: Request):
        agent_id = authenticate(request)
        if not body.ids:
            raise HTTPException(status_code=422, detail="ids 不能为空")
        if len(body.ids) > 500:
            raise HTTPException(status_code=422, detail="ids 最多 500 条")
        if any(row_id <= 0 for row_id in body.ids):
            raise HTTPException(status_code=422, detail="ids 必须是正整数")

        def check_row(row_id: int, row, status: str) -> Dict[str, Any]:
            if row is None:
                return {"id": row_id, "status": "rejected", "reason": "not_found"}
            source_scope, phase_hint, raw_text = row
            if source_scope is not None:
                return {
                    "id": row_id,
                    "status": "rejected",
                    "reason": f"source_scope_already_{source_scope}",
                }
            if phase_hint is None or not str(phase_hint).strip():
                return {"id": row_id, "status": "rejected", "reason": "phase_hint_empty"}
            return {
                "id": row_id,
                "status": status,
                "phase_hint": phase_hint,
                "preview_length": min(len(raw_text or ""), 200),
            }

        results = []
        seen = set()
        updated_count = 0
        with lock:
            conn = app.state.conn
            if body.dry_run:
                for row_id in body.ids:
                    if row_id in seen:
                        results.append({"id": row_id, "status": "rejected", "reason": "duplicate_id"})
                        continue
                    seen.add(row_id)
                    row = conn.execute(
                        "SELECT source_scope, phase_hint, raw_text FROM scratchpad_log WHERE id = ?",
                        (row_id,),
                    ).fetchone()
                    results.append(check_row(row_id, row, "would_update"))
            else:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for row_id in body.ids:
                        if row_id in seen:
                            results.append({"id": row_id, "status": "rejected", "reason": "duplicate_id"})
                            continue
                        seen.add(row_id)
                        row = conn.execute(
                            "SELECT source_scope, phase_hint, raw_text FROM scratchpad_log WHERE id = ?",
                            (row_id,),
                        ).fetchone()
                        result = check_row(row_id, row, "updated")
                        if result["status"] == "updated":
                            cursor = conn.execute(
                                "UPDATE scratchpad_log SET source_scope = 'dm' "
                                "WHERE id = ? AND source_scope IS NULL "
                                "AND phase_hint IS NOT NULL AND TRIM(phase_hint) <> ''",
                                (row_id,),
                            )
                            if cursor.rowcount != 1:
                                result = {
                                    "id": row_id,
                                    "status": "rejected",
                                    "reason": "row_changed",
                                }
                            else:
                                updated_count += 1
                        results.append(result)
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise

        if not body.dry_run:
            logger.info(
                "scratchpad_scope_backfill actor=%s at=%s requested=%d updated=%d",
                agent_id,
                datetime.now(timezone.utc).isoformat(),
                len(body.ids),
                updated_count,
            )
        eligible_statuses = {"would_update", "updated"}
        return {
            "dry_run": body.dry_run,
            "requested_count": len(body.ids),
            "eligible_count": sum(result["status"] in eligible_statuses for result in results),
            "updated_count": updated_count,
            "results": results,
        }

    @app.post("/v1/admin/living-state/visibility")
    def admin_set_visibility(body: VisibilityIn, request: Request):
        authenticate(request)
        if body.visibility not in (VISIBILITY_GROUP_OK, VISIBILITY_PRIVATE):
            raise HTTPException(
                status_code=422, detail=f"visibility 必须是 {VISIBILITY_GROUP_OK} 或 {VISIBILITY_PRIVATE}"
            )
        with lock:
            state = app.state.living.get_state(body.entity_id)
            if state is None:
                raise HTTPException(status_code=404, detail="living state not found")
            before = visibility_of(state)
            if not body.dry_run:
                app.state.living.set_visibility(body.entity_id, body.visibility)
        return {
            "entity_id": body.entity_id, "before": before, "after": body.visibility, "dry_run": body.dry_run,
        }

    @app.post("/v1/admin/living-state/rollback")
    def admin_rollback_living_state(body: RollbackIn, request: Request):
        authenticate(request)
        with lock:
            try:
                return app.state.living.rollback(
                    body.entity_id, body.to_version, body.history_id, body.dry_run, source="rollback"
                )
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc))
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc))

    @app.post("/v1/admin/living-state/tombstones")
    def admin_update_tombstone(body: TombstoneIn, request: Request):
        authenticate(request)
        with lock:
            try:
                return app.state.living.update_tombstone(
                    body.entity_id,
                    body.action,
                    index=body.index,
                    plan=body.plan,
                    new_plan=body.new_plan,
                    dry_run=body.dry_run,
                )
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc))
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc))

    @app.post("/v1/admin/relocate-facts")
    def admin_relocate_facts(body: RelocateIn, request: Request):
        authenticate(request)
        if not body.dry_run and not body.moves:
            raise HTTPException(status_code=422, detail="执行搬事实(dry_run=false)必须带人审过的非空 moves")
        moves = None if body.moves is None else [move.model_dump() for move in body.moves]
        try:
            return app.state.consolidator.relocate_facts(body.source_entity, moves, body.dry_run, lock=lock)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except RelocateError as exc:
            raise HTTPException(status_code=422, detail={"message": str(exc), "problems": exc.problems})
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

    @app.post("/v1/admin/expire-scratchpad")
    def admin_expire_scratchpad(body: ExpireIn, request: Request):
        authenticate(request)
        if not body.ids and not body.session_ids:
            raise HTTPException(status_code=422, detail="必须提供 ids 或 session_ids")
        if len(body.ids) > MAX_EXPIRE_IDS or len(body.session_ids) > MAX_EXPIRE_SESSIONS:
            raise HTTPException(
                status_code=422,
                detail=f"单次最多 {MAX_EXPIRE_IDS} 个 id、{MAX_EXPIRE_SESSIONS} 个会话",
            )
        with lock:
            return app.state.scratchpad.expire_rows(body.ids, body.session_ids, body.dry_run)

    @app.get("/v1/admin/memory-migration/runs")
    def admin_memory_migration_runs(
        request: Request, limit: int = 10, batch_id: Optional[str] = None, file: Optional[str] = None
    ):
        authenticate(request)
        with lock:
            return {"runs": recent_runs(app.state.conn, limit, batch_id, file)}

    @app.post("/v1/admin/memory-migration/rollback")
    def admin_memory_migration_rollback(body: MigrationRollbackIn, request: Request):
        authenticate(request)
        migrator = app.state.migrator
        if migrator is None:
            raise HTTPException(status_code=422, detail="内存数据库不支持外迁")
        try:
            return migrator.rollback(body.batch_id, body.dry_run)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @app.post("/v1/admin/seed")
    def admin_seed(request: Request):
        authenticate(request)
        if not admin_seed_allowed():
            raise HTTPException(
                status_code=403,
                detail="admin/seed 默认关闭:它会把预置示例卡重置为初始内容。确需调用时设置 CORTEX_ALLOW_ADMIN_SEED=1 后重启服务",
            )
        with lock:
            seed_initial_assets(app.state.conn)
        return {"status": "seeded"}

    return app
