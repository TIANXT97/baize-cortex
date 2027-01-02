"""活体卡可见性标签与会话范围:只有显式 dm 可召回项目记忆,拿不准一律按群聊。"""
from __future__ import annotations

from typing import Any, Dict, Optional

SCOPE_DM = "dm"
SCOPE_GROUP = "group"
VISIBILITY_KEY = "visibility"
VISIBILITY_GROUP_OK = "group_ok"
VISIBILITY_PRIVATE = "private"

_DM_CHAT_TYPES = frozenset({"dm", "p2p", "private", "direct"})


def scope_from_chat_type(chat_type: Any) -> str:
    """只有明确的私聊类型才是 dm;group、forum、空值、缺失、未知值一律 group(fail-closed)。"""
    if isinstance(chat_type, str) and chat_type.strip().lower() in _DM_CHAT_TYPES:
        return SCOPE_DM
    return SCOPE_GROUP


def normalize_scope(scope: Any) -> str:
    """服务端入参:缺失、空值、未知值一律 group,只有显式 dm 放行。"""
    if isinstance(scope, str) and scope.strip().lower() == SCOPE_DM:
        return SCOPE_DM
    return SCOPE_GROUP


def source_scope_skip_reason(scope: Optional[str]) -> Optional[str]:
    """只有明确来自 dm 的草稿才可固化或参与取代。"""
    if scope == SCOPE_DM:
        return None
    return "source_scope_group" if scope == SCOPE_GROUP else "source_scope_unknown"


def is_group_visible(state: Any) -> bool:
    """读取历史 group_ok 标签;标签本身不授权群聊召回项目卡。"""
    metadata = state.get("metadata") if isinstance(state, dict) else None
    return isinstance(metadata, dict) and metadata.get(VISIBILITY_KEY) == VISIBILITY_GROUP_OK


def visibility_of(state: Dict[str, Any]) -> str:
    return VISIBILITY_GROUP_OK if is_group_visible(state) else VISIBILITY_PRIVATE
