import os
import tempfile
from contextlib import contextmanager
from unittest import mock

from fastapi.testclient import TestClient

from tests.test_issue97_cortex_add_anchor import _add, _app, _decision, _facts

LIBRARY = "proj:library"
OLD = f"{LIBRARY} 端口为 8080。"
NEW = f"{LIBRARY} 端口为 9090。"


@contextmanager
def _library():
    with mock.patch.dict(os.environ, CORTEX_UNANCHORED_EXPLICIT="defer", CORTEX_FACT_ROUTING="log"):
        with tempfile.TemporaryDirectory() as directory, TestClient(_app(directory)) as tc:
            _decision(tc, LIBRARY, "资料库", "现状")
            yield tc


def _consolidate(tc):
    response = tc.post("/v1/sleep/consolidate", json={})
    assert response.status_code == 200, response.text
    return response.json()


def _assert_only_port(tc, log_id, text):
    facts = _facts(tc, LIBRARY)
    assert [(fact["id"], fact["text"]) for fact in facts] == [(log_id, text)]
    response = tc.post("/v1/recall", json={"query": "资料库端口", "scope": "dm"})
    assert response.status_code == 200, response.text
    recalled = response.json()
    assert recalled["strategy"] == "LIVING_STATE_DIRECT"
    assert recalled["state"]["entity_id"] == LIBRARY
    assert recalled["state"]["metadata"]["facts"] == facts
    assert not recalled.get("provisional_facts")


def test_anchor_conflict_stays_pending_across_retries_and_consolidations():
    with _library() as tc:
        old = _add(tc, OLD)
        assert _consolidate(tc)["archived_logs"] == 1

        new = _add(tc, NEW)
        assert new["route_status"] == "attribute_conflict"
        assert new["queued"] is True and new["routed_to"] is None
        _assert_only_port(tc, old["id"], OLD)

        replay = _add(tc, NEW)
        assert replay == {**new, "deduplicated": True}
        for _ in range(2):
            report = _consolidate(tc)
            assert report["archived_logs"] == 0
            item, = report["routing"]["items"]
            assert item["id"] == new["id"] and item["decision"] == "pending"
            assert item["reason"] == "attribute_conflict" and item["via"] == "anchor"
            _assert_only_port(tc, old["id"], OLD)


def test_anchor_same_value_and_different_attribute_write_immediately():
    with _library() as tc:
        first = _add(tc, OLD)
        _assert_only_port(tc, first["id"], OLD)
        same = _add(tc, OLD, session_id="another")
        other = _add(tc, f"{LIBRARY} 并发数为 4。")
        for result in (first, same, other):
            assert result["route_status"] == "matched" and result["routed_to"] == LIBRARY
            assert result["queued"] is False and result["deduplicated"] is False
        assert [f["id"] for f in _facts(tc, LIBRARY)] == [first["id"], same["id"], other["id"]]


def test_anchor_supersedes_replaces_the_conflicting_fact_immediately():
    with _library() as tc:
        old = _add(tc, OLD)
        response = tc.post("/v1/cortex/add", json={
            "session_id": "issue145", "category": "fact", "scope": "dm",
            "content": NEW, "supersedes_id": old["id"],
        })
        assert response.status_code == 200, response.text
        new = response.json()
        assert new["route_status"] == "matched" and new["routed_to"] == LIBRARY
        assert new["queued"] is False
        _assert_only_port(tc, new["id"], NEW)
        assert _facts(tc, LIBRARY)[0]["supersedes_id"] == old["id"]
        assert _consolidate(tc)["archived_logs"] == 1
        _assert_only_port(tc, new["id"], NEW)


if __name__ == "__main__":
    test_anchor_conflict_stays_pending_across_retries_and_consolidations()
    test_anchor_same_value_and_different_attribute_write_immediately()
    test_anchor_supersedes_replaces_the_conflicting_fact_immediately()
    print("Issue #145: 3 tests passed")
