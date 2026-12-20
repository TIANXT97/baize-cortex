"""Issue #97 第 2 阶段：追加定案与定向修正墓碑。"""
import os
import tempfile

from fastapi.testclient import TestClient

from baize.server.app import create_app
from baize.server.mcp_server import BaizeTools, TOOLS
from baize.storage.db import init_db

ENTITY = "proj:10router"
ORIGINAL = "保留现有网关路由策略"


def _app(directory):
    return create_app(os.path.join(directory, "test.db"), os.path.join(directory, "cold"))


def _decision(tc, entity_id, display_name, new_decision, **extra):
    response = tc.post("/v1/living-state/decision", json={
        "entity_id": entity_id,
        "display_name": display_name,
        "new_decision": new_decision,
        **extra,
    })
    assert response.status_code == 200, response.text
    return response.json()


def _state(tc, entity_id=ENTITY):
    response = tc.get(f"/v1/living-state/{entity_id}")
    assert response.status_code == 200, response.text
    return response.json()


def test_append_keeps_original_and_skips_tombstones_while_replace_is_unchanged():
    with tempfile.TemporaryDirectory() as directory, TestClient(_app(directory)) as tc:
        first = _decision(tc, ENTITY, "10router", ORIGINAL)
        assert first["tombstones"] == []

        appended = _decision(
            tc, ENTITY, "10router", "补充：灰度阶段保留旧出口", mode="append", superseded_plan=ORIGINAL,
        )
        expected = f"{ORIGINAL}\n\n补充：灰度阶段保留旧出口"
        assert appended["current_decision"] == expected
        assert appended["version"] == first["version"] + 1
        assert appended["tombstones"] == []
        history = tc.get(f"/v1/living-state/{ENTITY}/history").json()["history"]
        assert history[0]["current_decision"] == ORIGINAL

        replaced = _decision(tc, ENTITY, "10router", "迁移到新出口")
        assert replaced["current_decision"] == "迁移到新出口"
        assert replaced["version"] == appended["version"] + 1
        assert replaced["tombstones"][-1]["plan"] == expected


def test_mcp_update_decision_exposes_append_mode():
    conn = init_db(":memory:")
    try:
        tools = BaizeTools(conn)
        tools.update_decision({"entity_id": "proj:mcp", "display_name": "MCP", "new_decision": "原定案"})
        result = tools.update_decision({
            "entity_id": "proj:mcp", "display_name": "MCP", "new_decision": "追加说明", "mode": "append",
        })
        assert result["current_decision"] == "原定案\n\n追加说明"
        assert result["tombstones"] == []
        schema = TOOLS["baize_update_decision"]["inputSchema"]["properties"]["mode"]
        assert schema["enum"] == ["replace", "append"]
    finally:
        conn.close()


def test_synthetic_10router_false_tombstone_can_be_deleted_without_touching_other_card():
    with tempfile.TemporaryDirectory() as directory, TestClient(_app(directory)) as tc:
        metadata = {
            "aliases": ["10router", "十路由"],
            "linked_services": ["gateway", "scheduler"],
            "linkage_endpoint": "https://internal.example.test/route",
            "linkage_note": "保持既有服务关联",
        }
        _decision(tc, ENTITY, "10router 项目卡", ORIGINAL, metadata=metadata)
        other = _decision(tc, "proj:other", "其他项目", "其他卡定案", metadata={"aliases": ["Other"]})
        appended_text = f"{ORIGINAL}\n\n补充说明：上线窗口按既有计划执行"
        _decision(tc, ENTITY, "10router 项目卡", appended_text)
        before_delete = _state(tc)
        assert before_delete["tombstones"][0]["plan"] == ORIGINAL
        other_before = _state(tc, "proj:other")
        rows_before = tc.app.state.conn.execute(
            "SELECT * FROM living_state_history WHERE entity_id = ? ORDER BY id", (ENTITY,)
        ).fetchall()

        preview = tc.post("/v1/admin/living-state/tombstones", json={
            "entity_id": ENTITY, "action": "delete", "index": 0,
        })
        assert preview.status_code == 200, preview.text
        preview_body = preview.json()
        assert preview_body["dry_run"] is True and preview_body["changed"] is True
        assert preview_body["index"] == 0 and preview_body["before"]["plan"] == ORIGINAL
        assert preview_body["after"] is None
        assert _state(tc) == before_delete
        assert tc.app.state.conn.execute(
            "SELECT * FROM living_state_history WHERE entity_id = ? ORDER BY id", (ENTITY,)
        ).fetchall() == rows_before

        applied = tc.post("/v1/admin/living-state/tombstones", json={
            "entity_id": ENTITY, "action": "delete", "index": 0, "dry_run": False,
        })
        assert applied.status_code == 200, applied.text
        result = applied.json()
        after = _state(tc)
        assert result["dry_run"] is False and result["before"]["plan"] == ORIGINAL
        assert result["index"] == 0 and result["after"] is None
        assert after["tombstones"] == []
        assert after["current_decision"] == appended_text
        assert {key: after["metadata"][key] for key in metadata} == metadata
        assert _state(tc, "proj:other") == other_before
        history = tc.get(f"/v1/living-state/{ENTITY}/history").json()["history"]
        assert history[0]["source"] == "admin:tombstone"
        assert history[0]["tombstones"][0]["plan"] == ORIGINAL
        assert other["current_decision"] == "其他卡定案"


def test_tombstone_edit_matches_exact_plan_and_snapshots_before_execution():
    with tempfile.TemporaryDirectory() as directory, TestClient(_app(directory)) as tc:
        _decision(tc, ENTITY, "10router", "方案 A")
        _decision(tc, ENTITY, "10router", "方案 B")
        _decision(tc, ENTITY, "10router", "方案 A")
        preview = tc.post("/v1/admin/living-state/tombstones", json={
            "entity_id": ENTITY, "action": "edit", "plan": "方案 A", "new_plan": "已修正说明",
        })
        assert preview.status_code == 200, preview.text
        assert preview.json()["index"] == 0
        assert preview.json()["before"]["plan"] == "方案 A"
        assert preview.json()["after"]["plan"] == "已修正说明"
        assert _state(tc)["tombstones"][0]["plan"] == "方案 A"

        applied = tc.post("/v1/admin/living-state/tombstones", json={
            "entity_id": ENTITY, "action": "edit", "plan": "方案 A", "new_plan": "已修正说明",
            "dry_run": False,
        })
        assert applied.status_code == 200, applied.text
        state = _state(tc)
        assert state["tombstones"][0]["plan"] == "已修正说明"
        assert state["tombstones"][1]["plan"] == "方案 B"
        history = tc.get(f"/v1/living-state/{ENTITY}/history").json()["history"]
        assert history[0]["tombstones"][0]["plan"] == "方案 A"


def test_tombstone_management_rejects_invalid_or_ambiguous_targets():
    with tempfile.TemporaryDirectory() as directory, TestClient(_app(directory)) as tc:
        base = {"entity_id": ENTITY, "action": "delete"}
        assert tc.post("/v1/admin/living-state/tombstones", json={**base, "index": 0}).status_code == 404
        _decision(tc, ENTITY, "10router", "方案 A")
        _decision(tc, ENTITY, "10router", "方案 B")
        _decision(tc, ENTITY, "10router", "方案 A")

        _decision(tc, ENTITY, "10router", "方案 B")
        assert tc.post("/v1/admin/living-state/tombstones", json={**base, "index": -1}).status_code == 422
        assert tc.post("/v1/admin/living-state/tombstones", json={**base, "index": 99}).status_code == 422
        assert tc.post("/v1/admin/living-state/tombstones", json={**base, "plan": "不存在"}).status_code == 404
        assert tc.post("/v1/admin/living-state/tombstones", json={
            "entity_id": ENTITY, "action": "edit", "index": 0, "new_plan": "  ",
        }).status_code == 422
        assert tc.post("/v1/admin/living-state/tombstones", json={
            "entity_id": ENTITY, "action": "edit", "index": 0,
        }).status_code == 422
        assert tc.post("/v1/admin/living-state/tombstones", json={**base, "index": 0, "plan": "方案 A"}).status_code == 422
        assert tc.post("/v1/admin/living-state/tombstones", json={**base, "plan": "方案 A"}).status_code == 422
