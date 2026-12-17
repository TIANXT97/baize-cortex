"""Issue #108:非 DM 不召回任何项目记忆,只保留安全通用常驻规则。"""
import json
import os
import tempfile
from unittest.mock import patch

from fastapi.testclient import TestClient

from baize.client.outbox import Outbox
from baize.client.plugin import CortexClient
from baize.core.resident import TITLE
from baize.core.visibility import normalize_scope
from baize.server.app import create_app
from baize.server.mcp_server import BaizeTools

ENTITY = "proj:synthetic108"
NAME = "合成星桥工程"
ALIAS = "星桥别名一零八"
DECISION = "合成定案:连接 10.23.45.67,账号 fictional108@example.invalid,目录 /srv/synthetic108/private"
FACTS = [{"id": 1081, "text": "合成资产一 192.168.108.9"}, {"id": 1082, "text": "合成资产二 /opt/synthetic108/state"}]
RULE = "回答先给结论,不确定时明确说明。"
NON_DM = (None, "", "group", "forum", "channel", "unknown", "p2p", "private", "dm2")


def _populate(tc):
    response = tc.post("/v1/living-state/decision", json={
        "entity_id": ENTITY, "display_name": NAME, "new_decision": DECISION,
        "metadata": {"visibility": "group_ok", "aliases": [ALIAS], "facts": FACTS},
    })
    assert response.status_code == 200
    for node_id, label in ((ENTITY, NAME), ("topic:synthetic108", "合成外围话题")):
        assert tc.post("/v1/graph/node", json={"node_id": node_id, "label": label, "node_type": "concept"}).status_code == 200
    assert tc.post("/v1/graph/edge", json={
        "src_id": "topic:synthetic108", "dst_id": ENTITY, "rel_type": "depends_on", "valid_at": "2026-01-01 00:00:00",
    }).status_code == 200


def test_api_no_project_fields_for_missing_null_or_non_dm_scope():
    with tempfile.TemporaryDirectory() as directory:
        app = create_app(os.path.join(directory, "test.db"), os.path.join(directory, "cold"))
        with TestClient(app) as tc:
            _populate(tc)
            expected = {"scope": "group", "strategy": "NO_MATCH", "confidence": 0.0, "living_states": []}
            for query in (NAME, ALIAS, "合成定案", "合成外围话题", "合成资产一", ENTITY):
                assert tc.post("/v1/recall", json={"query": query}).json() == expected
                for scope in NON_DM:
                    response = tc.post("/v1/recall", json={"query": query, "scope": scope})
                    assert response.status_code == 200, scope
                    assert response.json() == expected, (query, scope)
            dm = tc.post("/v1/recall", json={"query": NAME, "scope": "dm"}).json()
            state = next(state for state in dm["living_states"] if state["entity_id"] == ENTITY)
            assert state["current_decision"] == DECISION
            assert state["metadata"]["facts"] == FACTS and state["metadata"]["aliases"] == [ALIAS]
            assert tc.get("/health").json()["recall_policy"] == "explicit-dm-only-v1"


def test_non_dm_short_circuits_before_project_storage_access():
    with tempfile.TemporaryDirectory() as directory:
        app = create_app(os.path.join(directory, "test.db"), os.path.join(directory, "cold"))
        with TestClient(app):
            router = app.state.router
            with patch.object(router, "_recall_all", side_effect=AssertionError("project access")):
                for scope in NON_DM:
                    assert normalize_scope(scope) == "group"
                    assert router.recall(NAME, scope=scope)["living_states"] == []
                assert router.recall(NAME)["living_states"] == []


def test_ppr_api_and_mcp_recall_cannot_bypass_scope_gate():
    with tempfile.TemporaryDirectory() as directory:
        app = create_app(os.path.join(directory, "test.db"), os.path.join(directory, "cold"))
        with TestClient(app) as tc:
            _populate(tc)
            tools = BaizeTools(app.state.conn)
            for scope_args in ({}, *({"scope": scope} for scope in NON_DM)):
                args = {"seed_nodes": {"topic:synthetic108": 1.0}, **scope_args}
                assert tc.post("/v1/recall/ppr", json=args).json() == {"scope": "group", "ranking": []}
                assert tools.recall_ppr(args) == []
                assert tools.recall({"query": NAME, **scope_args})["living_states"] == []
                assert tools.get_living_state({"entity_id": ENTITY, **scope_args}) is None
                assert tools.list_active_states(scope_args) == []
            dm_args = {"seed_nodes": {"topic:synthetic108": 1.0}, "scope": "dm"}
            assert any(row["node_id"] == ENTITY for row in tc.post("/v1/recall/ppr", json=dm_args).json()["ranking"])
            assert tools.recall_ppr(dm_args)
            assert tools.recall({"query": NAME, "scope": "dm"})["state"]["current_decision"] == DECISION
            assert tools.get_living_state({"entity_id": ENTITY, "scope": "dm"})["current_decision"] == DECISION
            assert tools.list_active_states({"scope": "dm"})


def test_client_never_requests_project_memory_outside_explicit_dm():
    leaky = {"scope": "group", "strategy": DECISION, "living_states": [{
        "entity_id": ENTITY, "display_name": NAME, "current_decision": DECISION,
        "metadata": {"visibility": "group_ok", "aliases": [ALIAS], "facts": FACTS},
    }], "withheld_entity_ids": [ENTITY], "ranking": [{"node_id": ENTITY}]}
    for echo in ("group", "dm", None):
        response = {key: value for key, value in leaky.items() if key != "scope"}
        if echo is not None:
            response["scope"] = echo
        calls = []

        def transport(*args):
            calls.append(args)
            return 200, response, {}

        with tempfile.TemporaryDirectory() as directory:
            client = CortexClient("http://testserver", None, "initial", Outbox(os.path.join(directory, "outbox.jsonl")), transport=transport)
            for index, chat_type in enumerate(("group", "forum", None, "", "unknown", 0, [])):
                sid = f"synthetic108-{index}"
                client.bind_session(sid, chat_type)
                assert client.recall_scoped(NAME, session_id=sid) is None
                assert client.prefetch(NAME, session_id=sid) == []
                assert client.prefetch(NAME, session_id=sid, as_text=True) == ""
            assert client.prefetch(NAME, session_id="unbound", as_text=True) == ""
            assert calls == []
            for index, chat_type in enumerate(("dm", "p2p", "direct", "private", " DM ")):
                sid = f"synthetic108-dm-{index}"
                client.bind_session(sid, chat_type)
                text = client.prefetch(NAME, session_id=sid, as_text=True)
                assert NAME in text and DECISION in text and FACTS[0]["text"] in text
                assert calls[-1][1]["scope"] == "dm"


def test_resident_api_revalidates_group_rules_and_keeps_dm_unchanged():
    with tempfile.TemporaryDirectory() as directory:
        app = create_app(os.path.join(directory, "test.db"), os.path.join(directory, "cold"))
        with TestClient(app) as tc:
            _populate(tc)
            assert tc.post("/v1/resident/rules", json={"text": RULE, "scope": "group_ok"}).status_code == 200
            assert tc.post("/v1/resident/rules", json={"text": DECISION, "scope": "group_ok"}).status_code == 422
            assert tc.post("/v1/resident/rules", json={"text": RULE, "scope": "group_ok", "moved_from": "USER.md"}).status_code == 422
            bad = tc.post("/v1/resident/rules", json={"text": DECISION, "scope": "dm"}).json()["rule"]
            profile = tc.post("/v1/resident/rules", json={"text": "合成个人偏好", "scope": "dm", "moved_from": "USER.md"}).json()["rule"]
            app.state.conn.execute("UPDATE resident_rules SET scope='group_ok' WHERE id IN (?,?)", (bad["id"], profile["id"]))
            app.state.conn.commit()
            for params in ({}, *({"scope": scope} for scope in NON_DM)):
                group = tc.get("/v1/resident", params=params).json()
                assert group["scope"] == "group" and [rule["text"] for rule in group["rules"]] == [RULE]
                assert DECISION not in json.dumps(group, ensure_ascii=False)
            dm = tc.get("/v1/resident", params={"scope": "dm"}).json()
            assert DECISION in dm["text"] and "合成个人偏好" in dm["text"]


def test_resident_client_ignores_free_text_title_and_scope_changed_cache():
    calls = []

    def transport(url, headers, timeout):
        calls.append(url)
        if "scope=dm" in url:
            return 200, {"scope": "dm", "title": TITLE, "text": DECISION}, {}
        return 200, {"scope": "group", "title": DECISION, "text": DECISION, "rules": [
            {"id": 1, "scope": "group_ok", "text": RULE},
            {"id": 2, "scope": "group_ok", "text": DECISION},
            {"id": 3, "scope": "dm", "text": "私有规则"},
        ]}, {}

    with tempfile.TemporaryDirectory() as directory:
        client = CortexClient("http://testserver", None, "s", Outbox(os.path.join(directory, "outbox.jsonl")), get_transport=transport)
        client.bind_session("s", "dm")
        assert DECISION in client.resident_block()
        client.bind_session("s", "unknown")
        assert client.resident_block() == f"{TITLE}\n- {RULE}"
        assert len(calls) == 2
        assert client.resident_block() == f"{TITLE}\n- {RULE}" and len(calls) == 2


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
    print("PASS Issue #108 project recall boundary")
