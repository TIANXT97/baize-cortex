"""Issue #100 phase 1: source scope persistence and fail-closed distillation."""

import json
import os
import sqlite3
import tempfile

from fastapi.testclient import TestClient

from baize.client.outbox import Outbox
from baize.client.plugin import CortexClient, SessionScopes
from baize.core.consolidator import DreamConsolidator
from baize.core.living_state import LivingStateManager
from baize.core.scratchpad import ScratchpadManager
from baize.server.app import create_app
from baize.storage.db import init_db


class _FactLLM:
    def chat(self, system, user):
        if "定案核实器" in system or "记忆核实器" in system:
            return json.dumps({"is_fact": True, "entity": "proj:alpha"})
        return json.dumps({"decision": "模型方案DM", "display_name": "阿尔法", "aliases": []})


def test_source_scope_migrates_as_nullable_checked_column():
    with tempfile.TemporaryDirectory() as directory:
        db_path = os.path.join(directory, "legacy.db")
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE scratchpad_log (id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, "
            "role TEXT NOT NULL, raw_text TEXT NOT NULL, phase_hint TEXT, noul_score REAL, "
            "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
        )
        conn.execute("INSERT INTO scratchpad_log (session_id, role, raw_text) VALUES ('old', 'user', '历史草稿')")
        conn.commit()
        conn.close()

        conn = init_db(db_path)
        try:
            columns = {row[1]: row for row in conn.execute("PRAGMA table_info(scratchpad_log)")}
            assert columns["source_scope"][3] == 0
            assert conn.execute("SELECT source_scope FROM scratchpad_log WHERE session_id = 'old'").fetchone() == (None,)
            for scope in ("dm", "group"):
                conn.execute(
                    "INSERT INTO scratchpad_log (session_id, role, raw_text, source_scope) VALUES (?, 'user', 'x', ?)",
                    (scope, scope),
                )
            try:
                conn.execute(
                    "INSERT INTO scratchpad_log (session_id, role, raw_text, source_scope) "
                    "VALUES ('bad', 'user', 'x', 'forum')"
                )
            except sqlite3.IntegrityError:
                conn.rollback()
            else:
                raise AssertionError("unsupported source_scope passed the schema check")
        finally:
            conn.close()


def test_write_endpoints_store_optional_scope_and_reject_invalid_values():
    with tempfile.TemporaryDirectory() as directory:
        app = create_app(os.path.join(directory, "test.db"), os.path.join(directory, "cold"))
        with TestClient(app) as client:
            dm = client.post("/v1/scratchpad/log", json={
                "session_id": "dm", "role": "user", "raw_text": "dm row", "scope": "dm",
            })
            group = client.post("/v1/scratchpad/log", json={
                "session_id": "group", "role": "user", "raw_text": "group row", "scope": "group",
            })
            old_client = client.post("/v1/scratchpad/log", json={
                "session_id": "old-client", "role": "user", "raw_text": "scope omitted",
            })
            assert dm.status_code == group.status_code == old_client.status_code == 200
            rows = app.state.conn.execute(
                "SELECT session_id, source_scope FROM scratchpad_log WHERE id IN (?, ?, ?) ORDER BY id",
                (dm.json()["id"], group.json()["id"], old_client.json()["id"]),
            ).fetchall()
            assert rows == [("dm", "dm"), ("group", "group"), ("old-client", None)]

            dm_add = client.post("/v1/cortex/add", json={
                "session_id": "dm-add", "content": "DM 明确记忆", "category": "fact", "scope": "dm",
            })
            group_add = client.post("/v1/cortex/add", json={
                "session_id": "group-add", "content": "群聊明确记忆", "category": "fact", "scope": "group",
            })
            assert dm_add.status_code == group_add.status_code == 200
            assert app.state.conn.execute(
                "SELECT session_id, source_scope FROM scratchpad_log WHERE id IN (?, ?) ORDER BY id",
                (dm_add.json()["id"], group_add.json()["id"]),
            ).fetchall() == [("dm-add", "dm"), ("group-add", "group")]

            for endpoint, payload in (
                ("/v1/scratchpad/log", {"session_id": "s", "role": "user", "raw_text": "x"}),
                ("/v1/cortex/add", {"session_id": "s", "content": "x", "category": "fact"}),
            ):
                response = client.post(endpoint, json={**payload, "scope": "forum"})
                assert response.status_code == 422, (endpoint, response.text)


def test_group_and_unknown_cortex_add_rows_cannot_use_the_immediate_anchor_route():
    with tempfile.TemporaryDirectory() as directory:
        app = create_app(os.path.join(directory, "test.db"), os.path.join(directory, "cold"))
        with TestClient(app) as client:
            created = client.post("/v1/living-state/decision", json={
                "entity_id": "proj:alpha", "display_name": "阿尔法", "new_decision": "DM 定案",
            })
            assert created.status_code == 200, created.text

            results = {}
            for scope in ("group", None):
                payload = {
                    "session_id": f"scope-{scope}",
                    "content": f"proj:alpha {scope or 'unknown'}来源事实",
                    "category": "fact",
                }
                if scope is not None:
                    payload["scope"] = scope
                response = client.post("/v1/cortex/add", json=payload)
                assert response.status_code == 200, response.text
                results[scope] = response.json()

            assert results["group"]["route_status"] == "source_scope_group"
            assert results[None]["route_status"] == "source_scope_unknown"
            assert all(result["queued"] and result["routed_to"] is None for result in results.values())
            assert [
                app.state.conn.execute(
                    "SELECT source_scope FROM scratchpad_log WHERE id = ?", (results[scope]["id"],)
                ).fetchone()[0]
                for scope in ("group", None)
            ] == ["group", None]
            state = client.get("/v1/living-state/proj:alpha").json()
            assert state["metadata"].get("facts", []) == []


def test_client_attaches_bound_scope_to_turn_and_explicit_writes():
    with tempfile.TemporaryDirectory() as directory:
        calls = []

        def transport(url, body, headers, timeout):
            calls.append((url, body.copy()))
            return 200, {"id": len(calls)}, {}

        scopes = SessionScopes()
        client = CortexClient(
            "http://cortex", None, "dm-session", Outbox(os.path.join(directory, "outbox.jsonl")),
            transport=transport, scopes=scopes,
        )
        client.bind_session("dm-session", "dm")
        client.sync_turn("dm user", "dm assistant", session_id="dm-session")
        client.cortex_add("explicit dm", "fact", "test", session_id="dm-session")

        client.bind_session("group-session", "forum")
        client.sync_turn("group user", "group assistant", session_id="group-session")
        client.cortex_add("explicit group", "fact", "test", session_id="group-session")

        log_calls = [(url, body) for url, body in calls if url.endswith("/v1/scratchpad/log")]
        add_calls = [(url, body) for url, body in calls if url.endswith("/v1/cortex/add")]
        assert [body["scope"] for _, body in log_calls] == ["dm", "dm", "group", "group"]
        assert [(body["session_id"], body["scope"]) for _, body in add_calls] == [
            ("dm-session", "dm"), ("group-session", "group"),
        ]


def test_distillation_promotes_only_dm_rows_and_reports_blocked_scopes():
    with tempfile.TemporaryDirectory() as directory:
        conn = init_db(os.path.join(directory, "test.db"))
        scratchpad = ScratchpadManager(conn)
        living = LivingStateManager(conn)
        living.update_decision("proj:alpha", "阿尔法", "旧定案")

        phase_ids = {
            scope: scratchpad.append_log(
                scope or "unknown", "user", f"proj:alpha 定案:{scope or 'unknown'}方案",
                phase_hint="approval", source_scope=scope,
            )
            for scope in ("dm", "group", None)
        }
        explicit_ids = {
            scope: scratchpad.add_explicit(
                scope or "unknown", f"proj:alpha {scope or 'unknown'}显式事实", "fact", "test",
                f"explicit-{scope}", "default", source_scope=scope,
            )
            for scope in ("dm", "group", None)
        }
        candidate_ids = {
            scope: scratchpad.append_log(
                scope or "unknown", "user", f"proj:alpha {scope or 'unknown'}候选事实",
                phase_hint="candidate", category="fact", source_scope=scope,
            )
            for scope in ("dm", "group", None)
        }

        report = DreamConsolidator(
            conn, llm_client=_FactLLM(), archive_dir=os.path.join(directory, "cold")
        ).run_consolidation()

        assert report["updated_states"] == ["proj:alpha"]
        state = living.get_state("proj:alpha")
        assert state["current_decision"] == "模型方案DM"
        assert {fact["id"] for fact in state["metadata"]["facts"]} == {
            explicit_ids["dm"], candidate_ids["dm"],
        }
        expected_blocked = {
            (phase_ids["group"], "source_scope_group"),
            (phase_ids[None], "source_scope_unknown"),
            (explicit_ids["group"], "source_scope_group"),
            (explicit_ids[None], "source_scope_unknown"),
            (candidate_ids["group"], "source_scope_group"),
            (candidate_ids[None], "source_scope_unknown"),
        }
        assert {(item["id"], item["reason"]) for item in report["source_scope_skipped"]} == expected_blocked
        assert {item["reason"] for item in report["candidates"]["skipped"]} >= {
            "source_scope_group", "source_scope_unknown",
        }
        remaining_ids = {row[0] for row in conn.execute("SELECT id FROM scratchpad_log")}
        assert remaining_ids == {
            phase_ids["group"], phase_ids[None], explicit_ids["group"], explicit_ids[None],
            candidate_ids["group"], candidate_ids[None],
        }
        assert report["routing"]["summary"]["pending_reasons"]["source_scope_group"] == 3
        assert report["routing"]["summary"]["pending_reasons"]["source_scope_unknown"] == 3
        conn.close()
