"""Issue #147: 只有私聊更正能让私聊旧记录过期或跳过固化。"""
import pytest

from baize.core.supersession import supersede
from tests import test_issue130_explicit_subject_routing as fixture

OLD = "proj:library 端口为 8080。"
NEW = "proj:library 端口为 9090。"
BLOCKED = (("group", "source_scope_group"), (None, "source_scope_unknown"))


def _expiry(conn, log_id):
    return conn.execute(
        "SELECT expired_at, invalid_at FROM scratchpad_log WHERE id = ?", (log_id,)
    ).fetchone()


def _assert_written(report, living, log_id, text):
    item = fixture._item(report, log_id)
    assert item["decision"] == "written" and item["target"] == fixture.LIBRARY
    assert report["archived_logs"] == 1
    facts = fixture._facts(living, fixture.LIBRARY)
    assert [(fact["id"], fact["text"]) for fact in facts] == [(log_id, text)]


def _assert_old_preserved(conn, living, worker, old, new, reason):
    assert _expiry(conn, old) == (None, None)
    report = worker.run_consolidation()
    _assert_written(report, living, old, OLD)
    item = fixture._item(report, new)
    assert item["decision"] == "pending" and item["reason"] == reason


def test_non_dm_correction_cannot_expire_or_suppress_dm_fact():
    for scope, reason in BLOCKED:
        with fixture._env() as (conn, sp, living, worker):
            old = fixture._add(conn, sp, OLD)
            new = fixture._add(conn, sp, NEW, scope=scope)
            with pytest.raises(ValueError, match=reason):
                supersede(conn, "scratchpad_log", new, old)
            assert conn.execute("SELECT supersedes_id FROM scratchpad_log WHERE id = ?", (new,)).fetchone() == (None,)
            _assert_old_preserved(conn, living, worker, old, new, reason)


def test_non_dm_legacy_link_cannot_suppress_dm_fact():
    for scope, reason in BLOCKED:
        with fixture._env() as (conn, sp, living, worker):
            old = fixture._add(conn, sp, OLD)
            new = fixture._add(conn, sp, NEW, scope=scope)
            conn.execute("UPDATE scratchpad_log SET supersedes_id = ? WHERE id = ?", (old, new))
            conn.commit()
            _assert_old_preserved(conn, living, worker, old, new, reason)


def test_dm_correction_requires_dm_target():
    for scope, reason in BLOCKED:
        with fixture._env() as (conn, sp, _, _):
            old = fixture._add(conn, sp, OLD, scope=scope)
            new = fixture._add(conn, sp, NEW)
            with pytest.raises(ValueError, match=reason):
                supersede(conn, "scratchpad_log", new, old)
            assert _expiry(conn, old) == (None, None)


def test_dm_correction_expires_old_fact_and_writes_only_new_fact():
    with fixture._env() as (conn, sp, living, worker):
        old = fixture._add(conn, sp, OLD)
        new = fixture._add(conn, sp, NEW)
        supersede(conn, "scratchpad_log", new, old)
        expired, invalid = _expiry(conn, old)
        assert expired and invalid
        report = worker.run_consolidation()
        assert fixture._item(report, old)["decision"] == "superseded"
        _assert_written(report, living, new, NEW)
        assert fixture._facts(living, fixture.LIBRARY)[0]["supersedes_id"] == old


if __name__ == "__main__":
    for name, test in sorted(globals().items()):
        if name.startswith("test_"):
            test()
