"""Fail-closed active project-card directory for prompt injection."""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List

from baize.core.fact_router import RESERVED_ENTITIES, anchor_key
from baize.core.visibility import SCOPE_DM, VISIBILITY_GROUP_OK, normalize_scope, visibility_of

DIRECTORY_MAX_CHARS = 600
DIRECTORY_MAX_CARDS = 64
OMITTED_MARKER = "…（省略 {count} 张）"


def _compact_label(value: Any, fallback: str = "") -> str:
    if not isinstance(value, str):
        return fallback
    text = re.sub(r"\s+", " ", value).strip()
    return text or fallback


def is_reserved_entity(entity_id: str) -> bool:
    if entity_id in RESERVED_ENTITIES:
        return True
    bare = entity_id[5:] if entity_id.startswith("proj:") else entity_id
    return f"proj:{anchor_key(bare)}" in RESERVED_ENTITIES


def _aliases(state: Dict[str, Any]) -> List[str]:
    metadata = state.get("metadata")
    values = metadata.get("aliases") if isinstance(metadata, dict) else []
    if not isinstance(values, list):
        return []
    result: List[str] = []
    seen = set()
    for value in values:
        alias = _compact_label(value)
        if alias and alias not in seen:
            seen.add(alias)
            result.append(alias)
    return result


def _eligible_states(states: Iterable[Dict[str, Any]], scope: Any) -> List[Dict[str, Any]]:
    normalized_scope = normalize_scope(scope)
    eligible = []
    for state in states:
        if not isinstance(state, dict) or state.get("status") != "ACTIVE":
            continue
        entity_id = _compact_label(state.get("entity_id"))
        if not entity_id.startswith("proj:") or is_reserved_entity(entity_id):
            continue
        if normalized_scope != SCOPE_DM and visibility_of(state) != VISIBILITY_GROUP_OK:
            continue
        display_name = _compact_label(state.get("display_name"), entity_id[5:])
        eligible.append({
            "entity_id": entity_id,
            "display_name": display_name,
            "aliases": _aliases(state),
            "visibility": visibility_of(state),
        })
    return eligible


def format_card(card: Dict[str, Any]) -> str:
    entity_id = _compact_label(card.get("entity_id"))
    if not entity_id.startswith("proj:") or is_reserved_entity(entity_id):
        return ""
    display_name = _compact_label(card.get("display_name"), entity_id[5:] if entity_id.startswith("proj:") else entity_id)
    aliases = card.get("aliases") if isinstance(card.get("aliases"), list) else []
    clean_aliases = [_compact_label(alias) for alias in aliases if _compact_label(alias)]
    alias_text = f";别名:{'、'.join(clean_aliases)}" if clean_aliases else ""
    return f"{entity_id}({display_name}{alias_text})"


def render_directory(cards: Iterable[Dict[str, Any]], omitted: int = 0, max_chars: int = DIRECTORY_MAX_CHARS) -> str:
    """Render only structured card fields and enforce the prompt-size ceiling."""
    max_chars = max(1, int(max_chars))
    lines: List[str] = []
    pending_omitted = max(0, int(omitted))
    for card in cards:
        line = format_card(card)
        if not line or line == "()":
            pending_omitted += 1
            continue
        if len(lines) >= DIRECTORY_MAX_CARDS:
            pending_omitted += 1
            continue
        candidate = "\n".join(lines + [line])
        if len(candidate) > max_chars:
            pending_omitted += 1
            continue
        lines.append(line)

    if pending_omitted:
        marker = OMITTED_MARKER.format(count=pending_omitted)
        while lines and len("\n".join(lines + [marker])) > max_chars:
            lines.pop()
            pending_omitted += 1
            marker = OMITTED_MARKER.format(count=pending_omitted)
        if len(marker) > max_chars:
            marker = marker[:max_chars]
        lines.append(marker)
    return "\n".join(lines)


def build_directory(states: Iterable[Dict[str, Any]], scope: Any, max_chars: int = DIRECTORY_MAX_CHARS) -> Dict[str, Any]:
    """Build a scope-filtered structured response without returning card contents."""
    eligible = _eligible_states(states, scope)
    rendered: List[Dict[str, Any]] = []
    omitted = 0
    for card in eligible:
        if len(rendered) >= DIRECTORY_MAX_CARDS:
            omitted += 1
            continue
        line = format_card(card)
        candidate = "\n".join([format_card(item) for item in rendered] + [line])
        if not line or len(candidate) > max_chars:
            omitted += 1
            continue
        rendered.append(card)
    if omitted:
        marker = OMITTED_MARKER.format(count=omitted)
        while rendered and len("\n".join([format_card(item) for item in rendered] + [marker])) > max_chars:
            rendered.pop()
            omitted += 1
            marker = OMITTED_MARKER.format(count=omitted)
    return {
        "scope": normalize_scope(scope),
        "cards": rendered,
        "omitted": omitted,
        "max_chars": max_chars,
    }
