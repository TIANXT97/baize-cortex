"""Issue #146: 待核更正只标记旧值，归档后仍可按原事实 ID 更正。"""
from unittest import mock

from tests.test_issue97_cortex_add_anchor import _add, _decision, _facts
from tests.test_issue145_cortex_add_conflict import LIBRARY, NEW, OLD, _consolidate, _library


def _correct(tc, old_id, content=NEW, *, scope="dm", session="correction"):
    return tc.post("/v1/cortex/add", json={
        "session_id": session, "scope": scope, "category": "fact",
        "content": content, "supersedes_id": old_id,
    })


def _recall(tc):
    response = tc.post("/v1/recall", json={"query": "资料库端口", "scope": "dm"})
    assert response.status_code == 200
    result = response.json()
    assert result["strategy"] == "LIVING_STATE_DIRECT"
    state = result["state"]
    assert state["entity_id"] == LIBRARY
    assert result["living_states"][0]["metadata"]["facts"] == state["metadata"]["facts"]
    assert not result.get("provisional_facts")
    return state["metadata"]["facts"]


def _history(tc):
    return tc.get(f"/v1/living-state/{LIBRARY}/history").json()["history"]


def test_pending_correction_marks_only_the_disputed_fact_without_writing_the_new_value():
    with _library() as tc:
        old = _add(tc, OLD)["id"]
        _add(tc, f"{LIBRARY} 并发数为 4。")
        original = _facts(tc, LIBRARY)
        assert _recall(tc) == original
        pending = "资料库端口为 9090。"
        response = _correct(tc, old, pending)
        assert response.status_code == 200
        new = response.json()
        assert new["queued"] and new["routed_to"] is None
        assert _correct(tc, old, pending).json() == {**new, "deduplicated": True}
        expected = [{**original[0], "disputed": True}, original[1]]
        assert _recall(tc) == expected
        for _ in range(2):
            report = _consolidate(tc)
            items = {item["id"]: item for item in report["routing"]["items"]}
            assert items[old]["decision"] == "superseded"
            assert items[new["id"]]["decision"] == "pending"
            assert items[new["id"]]["reason"] == "anchor_missing"
            assert _facts(tc, LIBRARY) == original
            assert _recall(tc) == expected

        withdrawn = tc.post("/v1/admin/expire-scratchpad", json={"ids": [new["id"]], "dry_run": False})
        assert withdrawn.status_code == 200 and withdrawn.json()["expired"] == 1
        assert _recall(tc) == original


def test_anchored_correction_before_and_after_archive_survives_retries():
    for archived in (False, True):
        with _library() as tc:
            conn = tc.app.state.conn
            old = _add(tc, OLD)["id"]
            if archived:
                assert _consolidate(tc)["archived_logs"] == 1
                assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (old,)).fetchone() is None
            response = _correct(tc, old)
            assert response.status_code == 200
            new = response.json()
            assert new["routed_to"] == LIBRARY and not new["queued"]
            assert conn.execute(
                "SELECT supersedes_id FROM scratchpad_log WHERE id = ?", (new["id"],)
            ).fetchone() == (old,)
            fact, = _facts(tc, LIBRARY)
            assert (fact["id"], fact["text"], fact["supersedes_id"]) == (new["id"], NEW, old)
            assert _recall(tc) == [fact]
            assert _correct(tc, old).json() == {**new, "deduplicated": True}
            assert _consolidate(tc)["archived_logs"] == 1
            history = _history(tc)
            assert any(f["id"] == old and f["text"] == OLD
                       for snapshot in history for f in snapshot["metadata"].get("facts", []))
            assert _correct(tc, old).json() == {**new, "deduplicated": True}
            assert _consolidate(tc)["archived_logs"] == 0
            assert _history(tc) == history
            assert _facts(tc, LIBRARY) == _recall(tc) == [fact]
            assert conn.execute(
                "SELECT src_id, dst_id FROM graph_edges WHERE rel_type = 'superseded_by'"
            ).fetchall() == [(f"mem:{old}", f"mem:{new['id']}")]


def test_archived_correction_does_not_admit_an_unrelated_pending_conflict():
    with _library() as tc:
        old = _add(tc, OLD)["id"]
        assert _consolidate(tc)["archived_logs"] == 1
        conflict = _add(tc, NEW)
        assert conflict["route_status"] == "attribute_conflict"
        assert _consolidate(tc)["archived_logs"] == 0
        corrected = f"{LIBRARY} 端口为 9191。"
        response = _correct(tc, old, corrected)
        assert response.status_code == 200
        for count in (1, 0):
            report = _consolidate(tc)
            assert report["archived_logs"] == count
            pending, = [item for item in report["routing"]["items"] if item["id"] == conflict["id"]]
            assert pending["decision"] == "pending" and pending["reason"] == "attribute_conflict"
            fact, = _recall(tc)
            assert (fact["id"], fact["text"], fact["supersedes_id"]) == (response.json()["id"], corrected, old)
            assert "disputed" not in fact


def test_archived_correction_checks_card_agent_scope_and_current_membership_atomically():
    with _library() as tc:
        other = "proj:other"
        _decision(tc, other, "其他项目", "现状")
        old = _add(tc, OLD)["id"]
        assert _consolidate(tc)["archived_logs"] == 1
        original, history = _facts(tc, LIBRARY), _history(tc)
        assert _correct(tc, 99999).status_code == 422
        assert _correct(tc, old, f"{other} 端口为 9191。").status_code == 422
        for scope in (None, "group"):
            rejected = _correct(tc, old, scope=scope)
            assert rejected.status_code == 422 and "source_scope" in rejected.json()["detail"]
        with mock.patch("baize.server.app.DEFAULT_AGENT", "other-agent"):
            rejected = _correct(tc, old)
            assert rejected.status_code == 422 and "agent" in rejected.json()["detail"]
        assert _facts(tc, LIBRARY) == _recall(tc) == original
        assert _history(tc) == history and _facts(tc, other) == []
        conn = tc.app.state.conn
        assert conn.execute("SELECT COUNT(*) FROM scratchpad_log").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM graph_edges WHERE rel_type = 'superseded_by'").fetchone() == (0,)

        assert _correct(tc, old).status_code == 200
        assert _correct(tc, 99999).status_code == 422
        assert _correct(tc, old, scope="group").status_code == 422
        assert _correct(tc, old, session="another").status_code == 422
        assert _consolidate(tc)["archived_logs"] == 1
        assert _correct(tc, old, session="another").status_code == 422
        assert _recall(tc)[0]["supersedes_id"] == old


def test_card_metadata_without_verified_source_cannot_establish_a_correction():
    with _library() as tc:
        fact = {"id": 99999, "text": OLD, "agent_id": "default", "source_scope": "dm"}
        response = tc.post("/v1/living-state/decision", json={
            "entity_id": LIBRARY, "display_name": "资料库", "new_decision": "现状",
            "metadata": {"facts": [fact]},
        })
        assert response.status_code == 200
        history = _history(tc)
        assert _correct(tc, fact["id"]).status_code == 422
        assert _history(tc) == history and _recall(tc) == [fact]
        assert _consolidate(tc)["routing"]["items"] == []


if __name__ == "__main__":
    for name, test in sorted(globals().items()):
        if name.startswith("test_"):
            test()
    print("Issue #146: 5 tests passed")
