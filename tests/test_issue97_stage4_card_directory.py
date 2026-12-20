"""Issue #97 phase 4: bounded, scope-safe active card directory."""

import os
import tempfile
from pathlib import Path
import shutil

from fastapi.testclient import TestClient

from baize.client.outbox import Outbox
from baize.client.plugin import CortexClient
from baize.core.card_directory import DIRECTORY_MAX_CHARS, build_directory, render_directory
from baize.server.app import create_app
from tests._hermes_patch import apply_patch_once


def _card(tc, entity_id, display_name, visibility="private", aliases=None):
    response = tc.post("/v1/living-state/decision", json={
        "entity_id": entity_id,
        "display_name": display_name,
        "new_decision": f"私有定案-{entity_id}",
        "metadata": {"visibility": visibility, "aliases": aliases or []},
    })
    assert response.status_code == 200


def test_server_directory_is_scope_filtered_and_returns_only_anchor_metadata():
    with tempfile.TemporaryDirectory() as directory:
        app = create_app(os.path.join(directory, "test.db"), os.path.join(directory, "cold"))
        with TestClient(app) as tc:
            _card(tc, "proj:private", "私有卡", aliases=["私有别名"])
            _card(tc, "proj:public", "群可见卡", "group_ok", ["群别名"])
            _card(tc, "proj:general_decisions", "保留卡", "group_ok", ["不应出现"])

            dm = tc.get("/v1/living-states/directory", params={"scope": "dm"}).json()
            assert dm["scope"] == "dm"
            assert {card["entity_id"] for card in dm["cards"]} == {"proj:private", "proj:public"}
            assert all(set(card) == {"entity_id", "display_name", "aliases", "visibility"} for card in dm["cards"])
            assert "私有定案" not in str(dm)

            for scope in (None, "", "group", "unknown", "p2p"):
                params = {} if scope is None else {"scope": scope}
                group = tc.get("/v1/living-states/directory", params=params).json()
                assert group["scope"] == "group"
                assert [card["entity_id"] for card in group["cards"]] == ["proj:public"]


def test_client_directory_keeps_dm_complete_but_group_fail_closed_and_caches():
    calls = []
    response = {
        "scope": "dm",
        "cards": [
            {"entity_id": "proj:private", "display_name": "私有卡", "aliases": ["私有别名"], "visibility": "private"},
            {"entity_id": "proj:public", "display_name": "群可见卡", "aliases": ["群别名"], "visibility": "group_ok"},
            {"entity_id": "proj:general_decisions", "display_name": "保留卡", "aliases": [], "visibility": "private"},
        ],
        "omitted": 0,
    }

    def transport(url, headers, timeout):
        calls.append(url)
        return 200, response, {}

    with tempfile.TemporaryDirectory() as directory:
        client = CortexClient("http://testserver", None, "s", Outbox(os.path.join(directory, "outbox.jsonl")), get_transport=transport)
        client.bind_session("s", "dm")
        assert client.project_card_directory() == "proj:private(私有卡;别名:私有别名)\nproj:public(群可见卡;别名:群别名)"
        assert client.project_card_directory() == client.project_card_directory()
        assert len(calls) == 1

        response["scope"] = "group"
        response["cards"].append({
            "entity_id": "proj:leak", "display_name": "不应泄露", "aliases": ["私卡别名"], "visibility": "private",
        })
        client.bind_session("group-s", "unknown")
        assert client.project_card_directory("group-s") == "proj:public(群可见卡;别名:群别名)"
        assert len(calls) == 2


def test_client_directory_failure_is_empty_and_only_requested_once():
    calls = []

    def transport(url, headers, timeout):
        calls.append(url)
        raise TimeoutError("synthetic directory timeout")

    with tempfile.TemporaryDirectory() as directory:
        client = CortexClient("http://testserver", None, "s", Outbox(os.path.join(directory, "outbox.jsonl")), get_transport=transport)
        client.bind_session("s", "dm")
        assert client.project_card_directory() == ""
        assert client.project_card_directory() == ""
        assert calls == ["http://testserver/v1/living-states/directory?scope=dm"]


def test_directory_render_is_bounded_and_marks_omitted_cards():
    cards = [
        {"entity_id": f"proj:card{index}", "display_name": "卡" * 100, "aliases": [], "visibility": "private"}
        for index in range(20)
    ]
    rendered = render_directory(cards)
    assert len(rendered) <= DIRECTORY_MAX_CHARS
    assert "省略" in rendered
    assert rendered.count("proj:") < len(cards)


def test_server_directory_budget_is_bounded_before_response():
    states = [
        {
            "status": "ACTIVE",
            "entity_id": f"proj:service{index}",
            "display_name": "服务卡" * 100,
            "metadata": {"aliases": []},
        }
        for index in range(20)
    ]
    body = build_directory(states, "dm")
    assert body["omitted"] > 0
    assert len(render_directory(body["cards"], body["omitted"])) <= DIRECTORY_MAX_CHARS


def test_issue97_stage4_hermes_patch_wires_directory_into_system_prompt_block():
    adapter_source = os.environ.get("BAIZE_HERMES_ADAPTER_SOURCE")
    if not adapter_source:
        return
    source_path = Path(adapter_source)
    with tempfile.TemporaryDirectory() as directory:
        target = Path(directory) / "plugins" / "cortex" / "__init__.py"
        target.parent.mkdir(parents=True)
        shutil.copyfile(source_path, target)
        patch_path = Path(__file__).resolve().parents[1] / "deploy" / "hermes_plugin_issue97_stage4.patch"
        assert apply_patch_once(target, patch_path, "self._client.project_card_directory")
        assert not apply_patch_once(target, patch_path, "self._client.project_card_directory")
        patched = target.read_text(encoding="utf-8")
        assert "self._client.project_card_directory" in patched
        assert "可用项目卡锚点" in patched
