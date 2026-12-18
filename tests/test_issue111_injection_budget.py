"""Issue #111: bound recall injection size and keep card decisions fair."""

import logging
import os
import tempfile

from baize.client.injection_budget import (
    DEFAULT_INJECT_MAX_CHARS,
    INJECT_MAX_CHARS_ENV,
    TRUNCATION_MARKER,
    InjectionLine,
    budget_injection_lines,
    configured_injection_max_chars,
)
from baize.client.outbox import Outbox
from baize.client.plugin import CortexClient


def _candidate_lines():
    lines = []
    for card, decision in (("甲", "定案甲"), ("乙", "定案乙"), ("丙", "定案丙")):
        entity_id = f"proj:{card}"
        lines.append(InjectionLine(
            {"id": entity_id, "kind": "living_state", "text": decision},
            f"- [living_state] [{card}] ", decision, entity_id, True,
        ))
        for index in range(10):
            text = f"{card}事实-{index}-" + ("内容" * 8)
            lines.append(InjectionLine(
                {"id": f"fact:{entity_id}:{index}", "kind": "fact", "text": text},
                f"- [fact] [{card}] ", text, entity_id, False,
            ))
    return lines


def test_budget_keeps_every_card_decision_and_marks_only_final_partial_line():
    selected = budget_injection_lines(_candidate_lines(), max_chars=140)
    text = "\n".join(rendered for _, rendered in selected)

    assert len(text) <= 140
    for decision in ("定案甲", "定案乙", "定案丙"):
        assert decision in text
    assert text.endswith(TRUNCATION_MARKER)
    assert len(selected) == len(text.splitlines())
    assert any("甲事实-0-内容内容" in rendered for _, rendered in selected)
    assert all(
        "内容内容内容内容内容内容内容内容" in rendered
        or TRUNCATION_MARKER in rendered
        or "定案" in rendered
        for _, rendered in selected
    )


def test_overlong_primary_lines_keep_one_marked_character_per_card_within_budget():
    lines = [
        InjectionLine(
            {"id": f"proj:{card}", "kind": "living_state", "text": "定案" + "内容" * 80},
            f"- [{card}] ",
            "定案" + "内容" * 80,
            f"proj:{card}",
            True,
        )
        for card in ("甲", "乙", "丙")
    ]
    minimum = sum(len(line.prefix) + 1 + len(TRUNCATION_MARKER) for line in lines)
    budget = minimum + len(lines) - 1

    selected = budget_injection_lines(lines, max_chars=budget)
    rendered = [text for _, text in selected]

    assert len("\n".join(rendered)) == budget
    assert all(text.startswith(line.prefix) for text, line in zip(rendered, lines))
    assert all(text.endswith(TRUNCATION_MARKER) for text in rendered)
    assert all(len(text) > len(line.prefix) + len(TRUNCATION_MARKER) for text, line in zip(rendered, lines))


def test_budget_uses_two_rounds_and_raw_client_count_matches_rendered_lines(monkeypatch):
    monkeypatch.setenv(INJECT_MAX_CHARS_ENV, "220")

    response = {
        "scope": "dm",
        "living_states": [],
    }
    for card in ("甲", "乙", "丙"):
        entity_id = f"proj:{card}"
        response["living_states"].append({
            "entity_id": entity_id,
            "display_name": card,
            "current_decision": f"定案{card}",
            "metadata": {"facts": [
                {"id": index, "text": f"{card}事实-{index}-" + ("内容" * 10)}
                for index in range(30)
            ]},
        })

    def transport(url, body, headers, timeout):
        return 200, response, {}

    with tempfile.TemporaryDirectory() as directory:
        client = CortexClient(
            "http://testserver",
            None,
            "dm",
            Outbox(os.path.join(directory, "outbox.jsonl")),
            transport=transport,
        )
        client.bind_session("dm", "dm")
        text = client.prefetch("项目", as_text=True)
        raw = client.prefetch("项目", as_text=False)

    assert len(text) <= 220
    assert all(f"定案{card}" in text for card in ("甲", "乙", "丙"))
    assert len(raw) == len(text.splitlines())
    assert text.count(TRUNCATION_MARKER) <= 1


def test_invalid_budget_falls_back_to_default_and_warns(monkeypatch, caplog):
    monkeypatch.setenv(INJECT_MAX_CHARS_ENV, "not-a-number")
    with caplog.at_level(logging.WARNING, logger="baize.injection_budget"):
        assert configured_injection_max_chars() == DEFAULT_INJECT_MAX_CHARS
    assert INJECT_MAX_CHARS_ENV in caplog.text
    assert "invalid" in caplog.text

    caplog.clear()
    monkeypatch.setenv(INJECT_MAX_CHARS_ENV, "0")
    with caplog.at_level(logging.WARNING, logger="baize.injection_budget"):
        assert configured_injection_max_chars() == DEFAULT_INJECT_MAX_CHARS
    assert "positive" in caplog.text

    caplog.clear()
    monkeypatch.setenv(INJECT_MAX_CHARS_ENV, " ")
    with caplog.at_level(logging.WARNING, logger="baize.injection_budget"):
        assert configured_injection_max_chars() == DEFAULT_INJECT_MAX_CHARS
    assert "invalid" in caplog.text


def test_default_budget_is_used_when_environment_variable_is_unset(monkeypatch):
    monkeypatch.delenv(INJECT_MAX_CHARS_ENV, raising=False)

    assert configured_injection_max_chars() == DEFAULT_INJECT_MAX_CHARS == 4000


if __name__ == "__main__":
    test_budget_keeps_every_card_decision_and_marks_only_final_partial_line()
    print("PASS issue111 injection budget")
