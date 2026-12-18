"""Issue #111: bound one recall injection without starving later cards."""

from __future__ import annotations

import logging
import os
from typing import Any, List, NamedTuple, Optional, Sequence, Tuple


log = logging.getLogger("baize.injection_budget")

INJECT_MAX_CHARS_ENV = "CORTEX_INJECT_MAX_CHARS"
DEFAULT_INJECT_MAX_CHARS = 4000
TRUNCATION_MARKER = "…(已截断)"
_UNSET = object()


class InjectionLine(NamedTuple):
    """A candidate rendered line and the card it belongs to."""

    item: Any
    prefix: str
    text: str
    group_id: str
    primary: bool

    @property
    def full_text(self) -> str:
        return f"{self.prefix}{self.text}"


def configured_injection_max_chars(raw: Optional[str] = _UNSET) -> int:
    """Return the configured per-call character budget, failing back safely."""
    value = os.environ.get(INJECT_MAX_CHARS_ENV) if raw is _UNSET else raw
    if value is None:
        return DEFAULT_INJECT_MAX_CHARS
    if not str(value).strip():
        log.warning(
            "%s=%r is invalid; using default %d characters",
            INJECT_MAX_CHARS_ENV,
            value,
            DEFAULT_INJECT_MAX_CHARS,
        )
        return DEFAULT_INJECT_MAX_CHARS
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        log.warning(
            "%s=%r is invalid; using default %d characters",
            INJECT_MAX_CHARS_ENV,
            value,
            DEFAULT_INJECT_MAX_CHARS,
        )
        return DEFAULT_INJECT_MAX_CHARS
    if parsed <= 0:
        log.warning(
            "%s=%r must be positive; using default %d characters",
            INJECT_MAX_CHARS_ENV,
            value,
            DEFAULT_INJECT_MAX_CHARS,
        )
        return DEFAULT_INJECT_MAX_CHARS
    return parsed


def _minimum_rendered_length(line: InjectionLine) -> int:
    return len(line.prefix) + 1 + len(TRUNCATION_MARKER)


def _render_within(line: InjectionLine, available: int) -> Optional[str]:
    """Render a complete line or a marked final truncation within ``available``."""
    full = line.full_text
    if len(full) <= available:
        return full
    text_chars = available - len(line.prefix) - len(TRUNCATION_MARKER)
    if text_chars <= 0:
        return None
    return f"{line.prefix}{line.text[:text_chars]}{TRUNCATION_MARKER}"


def _fair_primary_lines(
    primary: Sequence[InjectionLine], max_chars: int
) -> Optional[List[Tuple[Any, str]]]:
    """Keep one decision line per card when the primary round itself is large."""
    if not primary:
        return []
    available = max_chars - (len(primary) - 1)
    minimums = [_minimum_rendered_length(line) for line in primary]
    if available < sum(minimums):
        return None

    targets = [min(len(line.full_text), available // len(primary)) for line in primary]
    targets = [max(target, minimum) for target, minimum in zip(targets, minimums)]
    while sum(targets) < available:
        changed = False
        for index, line in enumerate(primary):
            if targets[index] < len(line.full_text):
                targets[index] += 1
                changed = True
                if sum(targets) >= available:
                    break
        if not changed:
            break

    rendered: List[Tuple[Any, str]] = []
    for line, target in zip(primary, targets):
        text = _render_within(line, target)
        if text is None:
            return None
        rendered.append((line.item, text))
    return rendered


def budget_injection_lines(
    lines: Sequence[InjectionLine], max_chars: Optional[int] = None
) -> List[Tuple[Any, str]]:
    """Select and render lines using a fair primary round followed by facts.

    The first round emits one primary line per card in input order. If those
    lines do not fit in the budget, they are fairly truncated and facts are
    omitted; this preserves the one-line-per-card invariant. Once all primary
    lines fit, the second round adds facts in their original order. A line
    that cannot fit is the only line that may be truncated, and it is marked
    explicitly before the budget is exhausted.
    """
    limit = configured_injection_max_chars() if max_chars is None else int(max_chars)
    if limit <= 0 or not lines:
        return []

    primary = [line for line in lines if line.primary]
    extras = [line for line in lines if not line.primary]
    if not primary:
        primary = [lines[0]]
        extras = list(lines[1:])

    full_primary_length = sum(len(line.full_text) for line in primary) + len(primary) - 1
    if full_primary_length > limit:
        return _fair_primary_lines(primary, limit) or []

    rendered: List[Tuple[Any, str]] = [(line.item, line.full_text) for line in primary]
    current_length = full_primary_length
    for line in extras:
        available = limit - current_length - 1
        if available <= 0:
            break
        text = _render_within(line, available)
        if text is None:
            break
        rendered.append((line.item, text))
        current_length += 1 + len(text)
        if len(text) < len(line.full_text):
            break
    return rendered
