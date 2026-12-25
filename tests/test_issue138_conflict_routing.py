"""Issue #138: conflict guard progress and source-ordered same-batch conflict resolution."""
import gzip
import json
import os
import threading
from contextlib import closing
from datetime import timedelta
from unittest import mock

from baize.core.consolidator import DreamConsolidator
from baize.storage.db import init_db
from tests import test_issue130_explicit_subject_routing as fixture
from tests import test_issue130_phase3_conflicts as conflicts

LIBRARY = fixture.LIBRARY
TIME_FORMAT = fixture.TIME_FORMAT
OLD_VALUE = conflicts.OLD_VALUE
NEW_VALUE = conflicts.NEW_VALUE
UNPARSED_OLD = "FileBox 当前状态有变化。"
UNPARSED_NEW = "FileBox 使用 Qwen3.8-27B。"
ANCHOR_CONFLICT = "proj:library FileBox 的附件上传大小已限制为 99 MB。"
ANCHOR_IMMUTABLE = "proj:library 于 2019 年完成首次部署。"


def _schedule(conn):
    return {
        row[0]: row[1:]
        for row in conn.execute(
            "SELECT log_id, attempts, last_outcome, last_attempt_at, next_retry_at FROM scratchpad_routing"
        )
    }


def _database(conn):
    return list(conn.iterdump())


def _facts(living, entity=LIBRARY):
    return living.get_state(entity)["metadata"].get("facts", [])


def _archive_ids(path):
    with gzip.open(path, "rt", encoding="utf-8") as archive:
        return [json.loads(line)["id"] for line in archive]


def _seed_card(living, text):
    living.update_decision(
        LIBRARY,
        "资料存储",
        "保持现有存储策略",
        metadata={"aliases": ["FileBox"], "facts": [{"id": 9001, "text": text, "created_at": "2026-12-18 12:00:00"}]},
    )


def _called_ids(llm, texts):
    by_text = {text: log_id for log_id, text in texts.items()}
    return [by_text[text] for _, user in llm.calls for text in by_text if text in user]


def test_guard_deferrals_persist_progress_without_cooldown_or_failure_backoff():
    for mode in ("log", "apply"):
        for reason, existing, incoming in (
            ("attribute_conflict", OLD_VALUE, NEW_VALUE),
            ("attribute_unparsed", UNPARSED_OLD, UNPARSED_NEW),
        ):
            llm = fixture._LLM(LIBRARY)
            with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
                _seed_card(living, existing)
                log_id = fixture._add(conn, scratchpad, incoming)
                now = fixture.NOW.strftime(TIME_FORMAT)
                for attempt in (1, 2):
                    report = worker.run_consolidation()
                    item = fixture._item(report, log_id)
                    assert item["decision"] == "pending" and item["reason"] == reason
                    assert item["target"] == LIBRARY and item["via"] == "model"
                    assert item["model_attempted"] is True
                    assert len(llm.calls) == attempt
                    assert report["archived_logs"] == 0 and not os.path.exists(worker.archive_dir)
                    assert [fact["id"] for fact in _facts(living)] == [9001]
                    assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (log_id,)).fetchone() == (log_id,)
                    assert _schedule(conn)[log_id] == (attempt, reason, now, now), (mode, reason)
                llm.failure = True
                failed = worker.run_consolidation()
                assert fixture._item(failed, log_id)["reason"] == "model_failed"
                due = (fixture.NOW + timedelta(hours=6)).strftime(TIME_FORMAT)
                assert _schedule(conn)[log_id] == (3, "model_failed", now, due)
                assert fixture._item(failed, log_id)["model_attempted"] is True


def test_conflict_progress_allows_explicit_supersedes_immediately():
    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, worker):
        _seed_card(living, OLD_VALUE)
        new = fixture._add(conn, scratchpad, NEW_VALUE)
        for attempt in (1, 2):
            report = worker.run_consolidation()
            assert fixture._item(report, new)["reason"] == "attribute_conflict"
            assert _schedule(conn)[new][:2] == (attempt, "attribute_conflict")
        conflicts._supersede_column(conn, new, 9001)
        report = worker.run_consolidation()
        item = fixture._item(report, new)
        assert item["decision"] == "written" and item["reason"] is None
        assert len(llm.calls) == 3 and report["archived_logs"] == 1
        assert _archive_ids(report["archive_file"]) == [new]
        assert [fact["id"] for fact in _facts(living)] == [new]
        assert _schedule(conn) == {}


def test_conflict_progress_rotates_queue_across_connections_in_log_mode():
    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "log") as (conn, scratchpad, living, worker):
        _seed_card(living, OLD_VALUE)
        texts = {}
        conflict_ids = []
        for value in range(21, 31):
            text = f"FileBox 的附件上传大小已限制为 {value} MB。"
            conflict_ids.append(fixture._add(conn, scratchpad, text, age=1))
            texts[conflict_ids[-1]] = text
        tail_ids = []
        for number in (11, 12):
            text = f"FileBox 的第{number}项附件策略已记录。"
            tail_ids.append(fixture._add(conn, scratchpad, text, age=1))
            texts[tail_ids[-1]] = text
        now = fixture.NOW.strftime(TIME_FORMAT)
        first = worker.run_consolidation()
        assert first["routing"]["summary"]["model_calls"] == 10
        assert _called_ids(llm, texts) == conflict_ids
        assert first["routing"]["summary"]["pending_reasons"] == {"attribute_conflict": 10, "model_cap": 2}
        assert set(_schedule(conn)) == set(conflict_ids)
        assert all(_schedule(conn)[log_id] == (1, "attribute_conflict", now, now) for log_id in conflict_ids)
        assert first["archived_logs"] == 0 and not os.path.exists(worker.archive_dir)

        path = conn.execute("PRAGMA database_list").fetchone()[2]
        conn.close()
        next_time = fixture.NOW + timedelta(days=1)
        with closing(init_db(path)) as reopened, mock.patch.object(fixture, "NOW", next_time):
            fresh_llm = fixture._LLM(LIBRARY)
            fresh = DreamConsolidator(reopened, worker.archive_dir, fresh_llm)
            second = fresh.run_consolidation()
            assert second["routing"]["summary"]["model_calls"] == 10
            assert _called_ids(fresh_llm, texts) == tail_ids + conflict_ids[:8]
            assert second["routing"]["summary"]["pending_reasons"] == {"attribute_conflict": 8, "model_cap": 2}
            assert all(fixture._item(second, log_id)["decision"] == "would_route" for log_id in tail_ids)
            state = _schedule(reopened)
            assert set(state) == set(conflict_ids + tail_ids)
            next_now = next_time.strftime(TIME_FORMAT)
            assert all(state[log_id] == (2, "attribute_conflict", next_now, next_now) for log_id in conflict_ids[:8])
            assert all(state[log_id] == (1, "attribute_conflict", now, now) for log_id in conflict_ids[8:])
            assert all(state[log_id][:2] == (1, "would_route") for log_id in tail_ids)
            assert second["archived_logs"] == 0 and not os.path.exists(worker.archive_dir)


def test_conflict_progress_rotates_queue_across_connections_in_apply_mode():
    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, worker):
        _seed_card(living, OLD_VALUE)
        texts = {}
        ids = []
        for value in range(21, 33):
            text = f"FileBox 的附件上传大小已限制为 {value} MB。"
            ids.append(fixture._add(conn, scratchpad, text, age=1))
            texts[ids[-1]] = text
        first = worker.run_consolidation()
        assert first["routing"]["summary"]["model_calls"] == 10
        assert _called_ids(llm, texts) == ids[:10]
        assert first["archive_file"] is None and first["archived_logs"] == 0
        assert set(_schedule(conn)) == set(ids[:10])
        assert _facts(living) == [{"id": 9001, "text": OLD_VALUE, "created_at": "2026-12-18 12:00:00"}]

        path = conn.execute("PRAGMA database_list").fetchone()[2]
        conn.close()
        next_time = fixture.NOW + timedelta(days=1)
        with closing(init_db(path)) as reopened, mock.patch.object(fixture, "NOW", next_time):
            fresh_llm = fixture._LLM(LIBRARY)
            fresh = DreamConsolidator(reopened, worker.archive_dir, fresh_llm)
            second = fresh.run_consolidation()
            assert second["routing"]["summary"]["model_calls"] == 10
            assert _called_ids(fresh_llm, texts) == ids[10:] + ids[:8]
            assert second["routing"]["summary"]["pending_reasons"] == {"attribute_conflict": 10, "model_cap": 2}
            assert second["archived_logs"] == 0 and not os.path.exists(worker.archive_dir)
            state = _schedule(reopened)
            assert set(state) == set(ids)
            next_now = next_time.strftime(TIME_FORMAT)
            assert all(state[log_id] == (2, "attribute_conflict", next_now, next_now) for log_id in ids[:8])
            assert all(state[log_id][:2] == (1, "attribute_conflict") for log_id in ids[8:])
            assert len(fresh.living.get_state(LIBRARY)["metadata"].get("facts", [])) == 1


def test_anchor_facts_bypass_budget_and_anchor_conflicts_do_not_record_progress():
    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, worker):
        _seed_card(living, OLD_VALUE)
        model_ids = [
            fixture._add(conn, scratchpad, f"FileBox 的附件上传大小已限制为 {value} MB。", age=1)
            for value in range(21, 31)
        ]
        anchor_conflict = fixture._add(conn, scratchpad, ANCHOR_CONFLICT)
        anchor_ok = fixture._add(conn, scratchpad, ANCHOR_IMMUTABLE)
        report = worker.run_consolidation()
        conflict_item = fixture._item(report, anchor_conflict)
        assert conflict_item["decision"] == "pending" and conflict_item["reason"] == "attribute_conflict"
        assert conflict_item["via"] == "anchor" and conflict_item["model_attempted"] is False
        assert fixture._item(report, anchor_ok)["decision"] == "written"
        assert fixture._item(report, anchor_ok)["via"] == "anchor"
        assert report["archived_logs"] == 1 and _archive_ids(report["archive_file"]) == [anchor_ok]
        assert [fact["id"] for fact in _facts(living)] == [9001, anchor_ok]
        assert set(_schedule(conn)) == set(model_ids)
        assert anchor_conflict not in _schedule(conn) and anchor_ok not in _schedule(conn)
        assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (anchor_conflict,)).fetchone() == (
            anchor_conflict,
        )


def test_dry_run_conflict_does_not_advance_schedule_or_write():
    for mode in ("log", "apply"):
        for reason, existing, incoming in (
            ("attribute_conflict", OLD_VALUE, NEW_VALUE),
            ("attribute_unparsed", UNPARSED_OLD, UNPARSED_NEW),
        ):
            llm = fixture._LLM(LIBRARY)
            with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
                _seed_card(living, existing)
                log_id = fixture._add(conn, scratchpad, incoming)
                before = _database(conn)
                changes = conn.total_changes
                preview = worker.run_consolidation(dry_run=True)
                item = fixture._item(preview, log_id)
                assert preview["status"] == "dry_run" and item["decision"] == "pending"
                assert item["reason"] == reason and item["model_attempted"] is True
                assert _database(conn) == before and conn.total_changes == changes
                assert _schedule(conn) == {} and not os.path.exists(worker.archive_dir)
                assert [fact["id"] for fact in _facts(living)] == [9001]
                real = worker.run_consolidation()
                assert fixture._item(real, log_id)["reason"] == reason
                now = fixture.NOW.strftime(TIME_FORMAT)
                assert _schedule(conn)[log_id] == (1, reason, now, now)


def test_conflict_progress_rechecks_concurrent_source_and_catalog_changes():
    for mode in ("log", "apply"):
        for edit, expected_reason in (
            ("raw_text = '另一条内容'", "source_rows_changed"),
            ("source_scope = 'group'", "source_rows_changed"),
            ("expired_at = CURRENT_TIMESTAMP", "source_rows_changed"),
            ("created_at = 'bad'", "source_rows_changed"),
            ("catalog", "catalog_changed"),
        ):
            llm = fixture._LLM(LIBRARY)
            with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
                _seed_card(living, OLD_VALUE)
                log_id = fixture._add(conn, scratchpad, NEW_VALUE)
                lock = threading.Lock()

                def edit_during_call(system, user, edit=edit):
                    assert not lock.locked() and not conn.in_transaction
                    with closing(init_db(conn.execute("PRAGMA database_list").fetchone()[2])) as other:
                        if edit == "catalog":
                            other.execute(
                                "UPDATE living_states SET display_name = '新名称' WHERE entity_id = ?",
                                (fixture.OTHER,),
                            )
                        else:
                            other.execute(f"UPDATE scratchpad_log SET {edit} WHERE id = ?", (log_id,))
                        other.commit()
                    return llm.answer

                llm.chat = edit_during_call
                report = worker.run_consolidation(lock=lock)
                assert report["archived_logs"] == 0 and not os.path.exists(worker.archive_dir)
                assert _schedule(conn) == {}
                assert fixture._item(report, log_id)["decision"] == "deferred"
                assert fixture._item(report, log_id)["reason"] == expected_reason
                assert [fact["id"] for fact in _facts(living)] == [9001]
                assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (log_id,)).fetchone() == (log_id,)


def test_conflict_progress_does_not_overwrite_newer_schedule():
    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, worker):
        _seed_card(living, OLD_VALUE)
        valid = fixture._add(conn, scratchpad, "FileBox 的附件上传大小已限制为 31 MB。")
        edited = fixture._add(conn, scratchpad, "FileBox 的附件上传大小已限制为 32 MB。")
        removed = fixture._add(conn, scratchpad, "FileBox 的附件上传大小已限制为 33 MB。")
        newer = fixture._add(conn, scratchpad, "FileBox 的附件上传大小已限制为 34 MB。")
        path = conn.execute("PRAGMA database_list").fetchone()[2]

        def concurrent_changes(system, user):
            if not llm.calls:
                with closing(init_db(path)) as other:
                    other.execute("UPDATE scratchpad_log SET raw_text = '已修改' WHERE id = ?", (edited,))
                    other.execute("DELETE FROM scratchpad_log WHERE id = ?", (removed,))
                    other.execute(
                        "INSERT INTO scratchpad_routing VALUES (?, 'newer', 3, 'model_unknown', "
                        "'2026-12-20 12:00:00', '2026-12-21 12:00:00')",
                        (newer,),
                    )
                    other.commit()
            llm.calls.append((system, user))
            return llm.answer

        llm.chat = concurrent_changes
        report = worker.run_consolidation()
        assert report["archived_logs"] == 0 and not os.path.exists(worker.archive_dir)
        assert [fact["id"] for fact in _facts(living)] == [9001]
        state = _schedule(conn)
        now = fixture.NOW.strftime(TIME_FORMAT)
        assert state[newer] == (3, "model_unknown", "2026-12-20 12:00:00", "2026-12-21 12:00:00")
        assert state[valid] == (1, "attribute_conflict", now, now)
        assert set(state) == {valid, newer}
        assert fixture._item(report, valid)["decision"] == "pending"
        assert fixture._item(report, valid)["reason"] == "attribute_conflict"
        for log_id, reason in ((edited, "source_rows_changed"), (removed, "source_rows_changed"),
                               (newer, "routing_changed")):
            assert fixture._item(report, log_id)["decision"] == "deferred"
            assert fixture._item(report, log_id)["reason"] == reason
        assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (removed,)).fetchone() is None


def test_same_batch_conflicts_follow_source_order_not_retry_queue_order():
    for prior_abstention in (True, False):
        llm = fixture._LLM("" if prior_abstention else LIBRARY)
        with fixture._env(llm, "apply") as (conn, scratchpad, living, worker):
            old = fixture._add(conn, scratchpad, OLD_VALUE, age=3)
            if prior_abstention:
                first = worker.run_consolidation()
                assert fixture._item(first, old)["reason"] == "model_unknown"
                assert _schedule(conn)[old][:2] == (1, "model_unknown")
            new = fixture._add(conn, scratchpad, NEW_VALUE, age=1)
            llm.answer = fixture._LLM(LIBRARY).answer
            llm.calls.clear()
            with mock.patch.object(fixture, "NOW", fixture.NOW + timedelta(days=1)):
                report = worker.run_consolidation()
            assert len(llm.calls) == 2
            calls_text = [user for _, user in llm.calls]
            expected_texts = (NEW_VALUE, OLD_VALUE) if prior_abstention else (OLD_VALUE, NEW_VALUE)
            assert all(expected in user for expected, user in zip(expected_texts, calls_text))
            assert fixture._item(report, old)["decision"] == "written"
            assert fixture._item(report, new)["decision"] == "pending"
            assert fixture._item(report, new)["reason"] == "attribute_conflict"
            assert report["archived_logs"] == 1 and _archive_ids(report["archive_file"]) == [old]
            assert [fact["id"] for fact in _facts(living)] == [old]
            next_now = (fixture.NOW + timedelta(days=1)).strftime(TIME_FORMAT)
            assert _schedule(conn)[new] == (1, "attribute_conflict", next_now, next_now)


def test_same_timestamp_conflicts_follow_id_not_retry_queue_order():
    llm = fixture._LLM("")
    with fixture._env(llm, "apply") as (conn, scratchpad, living, worker):
        old = fixture._add(conn, scratchpad, OLD_VALUE, age=1)
        assert fixture._item(worker.run_consolidation(), old)["reason"] == "model_unknown"
        new = fixture._add(conn, scratchpad, NEW_VALUE, age=1)
        created = conn.execute("SELECT created_at FROM scratchpad_log WHERE id = ?", (old,)).fetchone()[0]
        assert conn.execute("SELECT created_at FROM scratchpad_log WHERE id = ?", (new,)).fetchone()[0] == created
        llm.answer = fixture._LLM(LIBRARY).answer
        llm.calls.clear()
        with mock.patch.object(fixture, "NOW", fixture.NOW + timedelta(days=1)):
            report = worker.run_consolidation()
        assert len(llm.calls) == 2
        assert NEW_VALUE in llm.calls[0][1] and OLD_VALUE in llm.calls[1][1]
        assert fixture._item(report, old)["decision"] == "written"
        assert fixture._item(report, new)["decision"] == "pending"
        assert fixture._item(report, new)["reason"] == "attribute_conflict"
        assert [fact["id"] for fact in _facts(living)] == [old]


def test_same_batch_conflict_resolution_and_supersedes_in_log_mode():
    llm = fixture._LLM("")
    with fixture._env(llm, "log") as (conn, scratchpad, living, worker):
        old = fixture._add(conn, scratchpad, OLD_VALUE, age=3)
        assert fixture._item(worker.run_consolidation(), old)["reason"] == "model_unknown"
        new = fixture._add(conn, scratchpad, NEW_VALUE, age=1)
        llm.answer = fixture._LLM(LIBRARY).answer
        llm.calls.clear()
        with mock.patch.object(fixture, "NOW", fixture.NOW + timedelta(days=1)):
            report = worker.run_consolidation()
        assert NEW_VALUE in llm.calls[0][1] and OLD_VALUE in llm.calls[1][1]
        assert fixture._item(report, old)["decision"] == "would_route"
        assert fixture._item(report, new)["decision"] == "would_route"
        assert report["archived_logs"] == 0 and _facts(living) == []


def test_log_suggestions_do_not_block_later_anchor_write():
    for supersedes in (False, True):
        llm = fixture._LLM(LIBRARY)
        with fixture._env(llm, "log") as (conn, scratchpad, living, worker):
            old = fixture._add(conn, scratchpad, OLD_VALUE, age=2)
            new = fixture._add(conn, scratchpad, "proj:library " + NEW_VALUE, age=1)
            if supersedes:
                conn.execute("UPDATE scratchpad_log SET supersedes_id = ? WHERE id = ?", (old, new))
                conn.commit()
            report = worker.run_consolidation()
            if supersedes:
                assert fixture._item(report, old)["decision"] == "superseded"
            else:
                assert fixture._item(report, old)["decision"] == "would_route"
            assert fixture._item(report, new)["decision"] == "written"
            assert fixture._item(report, new)["via"] == "anchor"
            assert [fact["id"] for fact in _facts(living)] == [new]
            assert report["archived_logs"] == 1 and _archive_ids(report["archive_file"]) == [new]


class _RoutingAndCandidateLLM:
    def __init__(self):
        self.calls = []

    def chat(self, system, user):
        self.calls.append((system, user))
        if "记忆核实器" in system:
            return json.dumps({"is_fact": True, "entity": LIBRARY}, ensure_ascii=False)
        return json.dumps({"entity": LIBRARY}, ensure_ascii=False)


def test_log_suggestion_with_supersedes_does_not_alter_later_real_write_conflict():
    for later_kind in ("anchor", "candidate"):
        llm = _RoutingAndCandidateLLM()
        with fixture._env(llm, "log") as (conn, scratchpad, living, worker):
            _seed_card(living, OLD_VALUE)
            suggestion = fixture._add(conn, scratchpad, NEW_VALUE, age=2)
            conn.execute("UPDATE scratchpad_log SET supersedes_id = ? WHERE id = ?", (9001, suggestion))
            if later_kind == "anchor":
                later = fixture._add(conn, scratchpad, "proj:library " + NEW_VALUE, age=1)
            else:
                later = scratchpad.append_log("s", "user", NEW_VALUE, source_scope="dm")
                scratchpad.mark_judged(later, "candidate", 0.9, "batch_judge", None)
                conn.execute(
                    "UPDATE scratchpad_log SET created_at = ? WHERE id = ?",
                    ((fixture.NOW - timedelta(days=1)).strftime(TIME_FORMAT), later),
                )
            conn.commit()
            report = worker.run_consolidation()
            assert fixture._item(report, suggestion)["decision"] == "would_route"
            later_item = fixture._item(report, later)
            assert later_item["decision"] == "pending"
            assert later_item["reason"] == "attribute_conflict"
            assert [fact["id"] for fact in _facts(living)] == [9001]
            assert report["archived_logs"] == 0 and not os.path.exists(worker.archive_dir)


if __name__ == "__main__":
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_") and callable(value)]
    for test in tests:
        test()
    print(f"Issue #138 conflict routing: {len(tests)} tests passed")
