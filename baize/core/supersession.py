"""supersedes_id 写入校验:同一事务内让旧记录认知过期、现实失效。"""
import sqlite3
from datetime import datetime, timezone
from typing import Iterator, Optional

from baize.core.living_state import LivingStateManager
from baize.core.visibility import source_scope_skip_reason
from baize.storage.migrations import BACKFILL_SOURCE


def _active_fact_cards(conn: sqlite3.Connection, log_id: int) -> Iterator[str]:
    for state in LivingStateManager(conn).list_active_states():
        facts = state["metadata"].get("facts")
        if isinstance(facts, list) and any(
            isinstance(fact, dict) and type(fact.get("id")) is int and fact["id"] == log_id
            for fact in facts
        ):
            yield state["entity_id"]


def _require_dm(label: str, scope: Optional[str]) -> None:
    reason = source_scope_skip_reason(scope)
    if reason:
        raise ValueError(f"{label}的 source_scope 必须为 dm ({reason})")


def supersede(
    conn: sqlite3.Connection, table: str, new_id: int, old_id: int, commit: bool = True,
    *, target_entity_id: Optional[str] = None,
) -> None:
    if table not in BACKFILL_SOURCE:
        raise ValueError(f"不支持的表: {table}")
    if new_id == old_id:
        raise ValueError("记录不能推翻自身")

    scope_column = "source_scope" if table == "scratchpad_log" else "NULL"
    source = f"COALESCE(agent_id, 'default'), {scope_column}"
    new = conn.execute(f"SELECT {source}, valid_at FROM {table} WHERE rowid = ?", (new_id,)).fetchone()
    if new is None:
        raise ValueError("新记录不存在")
    agent, scope, valid_at = new
    if table == "scratchpad_log":
        _require_dm("新记录", scope)

    old = conn.execute(f"SELECT {source} FROM {table} WHERE rowid = ?", (old_id,)).fetchone()
    archived = old is None
    if table == "scratchpad_log" and target_entity_id is not None:
        cards = set(_active_fact_cards(conn, old_id))
        if cards and cards != {target_entity_id}:
            raise ValueError("被推翻的事实不属于同一张卡")
        # 必须在合并移除旧事实前核验。历史快照、来源索引单独都不能证明事实仍在役。
        if archived and cards:
            old = conn.execute(
                "SELECT agent_id, source_scope FROM archived_fact_sources "
                "WHERE log_id = ? AND entity_id = ?", (old_id, target_entity_id),
            ).fetchone()
    if old is None:
        raise ValueError("被推翻的记录不存在")
    old_agent, old_scope = old
    if agent != old_agent:
        raise ValueError("被推翻的记录不属于同一 agent")
    if table == "scratchpad_log":
        _require_dm("被推翻的记录", old_scope)

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    try:
        conn.execute(f"UPDATE {table} SET supersedes_id = ? WHERE rowid = ?", (old_id, new_id))
        if not archived:
            conn.execute(
                f"UPDATE {table} SET expired_at = COALESCE(expired_at, ?), invalid_at = COALESCE(invalid_at, ?) "
                f"WHERE rowid = ?",
                (now, valid_at or now, old_id),
            )
        if commit:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
