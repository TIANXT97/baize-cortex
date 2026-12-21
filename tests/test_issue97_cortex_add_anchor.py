"""Issue #97 phase 1: cortex_add immediately routes leading anchors to active cards."""
import os
import tempfile

from fastapi.testclient import TestClient

from baize.client.plugin import WRITE_FAILED_ORIGIN
from baize.server.app import create_app


ALPHA = "proj:alpha_hub"
BETA = "proj:beta_router"
GENERAL = "proj:general_decisions"


def _app(directory):
    return create_app(os.path.join(directory, "issue97.db"), os.path.join(directory, "cold"))


def _decision(tc, entity_id, display_name, decision, aliases=None, visibility=None):
    metadata = {}
    if aliases is not None:
        metadata["aliases"] = aliases
    if visibility is not None:
        metadata["visibility"] = visibility
    payload = {
        "entity_id": entity_id,
        "display_name": display_name,
        "new_decision": decision,
    }
    if metadata:
        payload["metadata"] = metadata
    response = tc.post("/v1/living-state/decision", json=payload)
    assert response.status_code == 200, response.text


def _add(tc, content, session_id="issue97"):
    response = tc.post(
        "/v1/cortex/add",
        json={
            "session_id": session_id,
            "content": content,
            "category": "fact",
            "reason": "issue97 test",
            "scope": "dm",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _facts(tc, entity_id):
    response = tc.get(f"/v1/living-state/{entity_id}")
    assert response.status_code == 200, response.text
    return response.json()["metadata"].get("facts", [])


def test_leading_anchor_is_written_and_recalled_before_consolidation():
    with tempfile.TemporaryDirectory() as directory:
        with TestClient(_app(directory)) as tc:
            _decision(tc, ALPHA, "阿尔法枢纽", "保持原定案")
            added = _add(tc, f"{ALPHA} 即时事实 CORTEX97_ROUTE")

            assert added["routed_to"] == ALPHA
            assert added["queued"] is False
            assert added["route_status"] == "matched"
            assert added["deduplicated"] is False
            facts = _facts(tc, ALPHA)
            assert [fact["id"] for fact in facts] == [added["id"]]
            assert facts[0]["text"] == f"{ALPHA} 即时事实 CORTEX97_ROUTE"
            assert facts[0]["category"] == "fact"
            assert facts[0]["reason"] == "issue97 test"
            assert facts[0]["created_at"]

            recalled = tc.post(
                "/v1/recall",
                json={"query": "CORTEX97_ROUTE", "scope": "dm"},
            )
            assert recalled.status_code == 200, recalled.text
            assert recalled.json()["state"]["entity_id"] == ALPHA

            before = tc.get(f"/v1/living-state/{ALPHA}").json()
            report = tc.post("/v1/sleep/consolidate", json={}).json()
            assert report["archived_logs"] == 1, report
            after = tc.get(f"/v1/living-state/{ALPHA}").json()
            assert after["current_decision"] == before["current_decision"]
            assert after["tombstones"] == before["tombstones"]
            assert [fact["id"] for fact in after["metadata"]["facts"]] == [added["id"]]


def _add_failed_user_write(tc, content):
    response = tc.post(
        "/v1/cortex/add",
        json={
            "session_id": "issue97-failed-user",
            "content": content,
            "category": "fact",
            "reason": "issue97 failed write",
            "origin": WRITE_FAILED_ORIGIN,
            "moved_from": "USER.md",
            "scope": "dm",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_user_file_failed_write_routes_to_stored_profile_anchor_once():
    with tempfile.TemporaryDirectory() as directory:
        with TestClient(_app(directory)) as tc:
            _decision(tc, "proj:user_profile", "用户档案", "用户档案定案", visibility="private")
            _decision(tc, ALPHA, "阿尔法枢纽", "阿尔法定案")
            content = f"{ALPHA} USER.md 失败写入事实 CORTEX97_FAILED"
            added = _add_failed_user_write(tc, content)

            assert added["routed_to"] == "proj:user_profile"
            assert added["queued"] is False
            assert [fact["id"] for fact in _facts(tc, ALPHA)] == []
            assert [fact["id"] for fact in _facts(tc, "proj:user_profile")] == [added["id"]]
            assert _facts(tc, "proj:user_profile")[0]["text"] == f"proj:user_profile {content}"

            report = tc.post("/v1/sleep/consolidate", json={}).json()
            assert report["archived_logs"] == 1, report
            assert [fact["id"] for fact in _facts(tc, ALPHA)] == []
            assert [fact["id"] for fact in _facts(tc, "proj:user_profile")] == [added["id"]]


def test_alias_anchor_routes_to_the_active_card():
    with tempfile.TemporaryDirectory() as directory:
        with TestClient(_app(directory)) as tc:
            _decision(tc, ALPHA, "阿尔法枢纽", "原定案", aliases=["alpha-alias"])
            added = _add(tc, "proj:alpha-alias 别名事实 CORTEX97_ALIAS")
            assert added["routed_to"] == ALPHA
            assert [fact["id"] for fact in _facts(tc, ALPHA)] == [added["id"]]


def test_unknown_reserved_ambiguous_and_missing_anchors_stay_queued():
    with tempfile.TemporaryDirectory() as directory:
        with TestClient(_app(directory)) as tc:
            _decision(tc, ALPHA, "阿尔法枢纽", "阿尔法定案", aliases=["shared-anchor"])
            _decision(tc, BETA, "贝塔路由", "贝塔定案", aliases=["shared-anchor"])
            cases = [
                ("proj:not_a_card 未知锚点 CORTEX97_UNKNOWN", "unknown"),
                (f"{GENERAL} 保留锚点 CORTEX97_RESERVED", "reserved"),
                ("proj:shared-anchor 歧义锚点 CORTEX97_AMBIGUOUS", "ambiguous"),
                ("无锚点事实 CORTEX97_PLAIN", "no_anchor"),
            ]
            added = [_add(tc, content, session_id=f"issue97-{index}") for index, (content, _) in enumerate(cases)]

            for response, (_, status) in zip(added, cases):
                assert response["routed_to"] is None
                assert response["queued"] is True
                assert response["route_status"] == status
            assert _facts(tc, ALPHA) == []
            assert _facts(tc, BETA) == []
            assert tc.get(f"/v1/living-state/{GENERAL}").status_code == 404

            rows = tc.app.state.conn.execute(
                "SELECT id, phase_hint FROM scratchpad_log ORDER BY id"
            ).fetchall()
            assert len(rows) == len(cases)
            assert all(phase_hint == "explicit_addition" for _, phase_hint in rows)


def test_replay_is_idempotent_and_nightly_merge_deduplicates_by_fact_id():
    with tempfile.TemporaryDirectory() as directory:
        with TestClient(_app(directory)) as tc:
            _decision(tc, ALPHA, "阿尔法枢纽", "不变定案")
            content = f"{ALPHA} 幂等事实 CORTEX97_IDEMPOTENT"
            first = _add(tc, content)
            second = _add(tc, content)

            assert second["id"] == first["id"]
            assert second["deduplicated"] is True
            assert second["routed_to"] == ALPHA
            assert [fact["id"] for fact in _facts(tc, ALPHA)] == [first["id"]]
            assert tc.app.state.conn.execute(
                "SELECT COUNT(*) FROM scratchpad_log WHERE phase_hint = 'explicit_addition'"
            ).fetchone()[0] == 1

            report = tc.post("/v1/sleep/consolidate", json={}).json()
            assert report["archived_logs"] == 1, report
            assert [fact["id"] for fact in _facts(tc, ALPHA)] == [first["id"]]
