"""Issue #133: durable scheduling for explicit fact routing, without real model calls."""
import gzip
import json
import os
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest import mock

from baize.core.consolidator import DreamConsolidator
from baize.storage.db import init_db
from tests import test_issue130_explicit_subject_routing as fixture


def _batch(conn, scratchpad, count=12):
    return [fixture._add(conn, scratchpad, f"FileBox 的第{number}项附件策略已记录。", age=1)
            for number in range(1, count + 1)]


def _called(llm):
    return [int(user.split("第")[1].split("项")[0]) for _, user in llm.calls]


def _schedule(conn):
    return {row[0]: row[1:] for row in conn.execute(
        "SELECT log_id, attempts, last_outcome, next_retry_at FROM scratchpad_routing"
    )}


def _database(conn, *, except_schedule=False):
    return list(conn.iterdump()) if not except_schedule else [
        line for line in conn.iterdump() if not line.startswith('INSERT INTO "scratchpad_routing"')
    ]


def _reopen(conn):
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    conn.close()
    return closing(init_db(path))


def test_unknown_head_survives_connection_restart_and_cap_does_not_count():
    llm = fixture._LLM("")
    with fixture._env(llm, "log") as (conn, scratchpad, living, worker):
        ids = _batch(conn, scratchpad)
        first = worker.run_consolidation()
        assert first["routing"]["summary"]["pending_reasons"] == {"model_unknown": 10, "model_cap": 2}
        assert _called(llm) == ids[:10]
        with _reopen(conn) as reopened:
            fresh = DreamConsolidator(reopened, worker.archive_dir, llm)
            second = fresh.run_consolidation()
            assert _called(llm) == ids
            assert second["routing"]["summary"]["pending_reasons"] == {"model_retry_wait": 10, "model_unknown": 2}
            for log_id in ids:
                assert fixture._item(first, log_id)["model_attempted"] == (log_id in ids[:10])
                assert fixture._item(second, log_id)["model_attempted"] == (log_id in ids[10:])
            state = _schedule(reopened)
            assert set(state) == set(ids) and all(row[:2] == (1, "model_unknown") for row in state.values())
            assert fresh.run_consolidation()["routing"]["summary"]["model_calls"] == 0
            assert reopened.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_log_success_rotates_even_after_cooldown_and_only_changes_scheduling():
    llm = fixture._LLM()
    with fixture._env(llm, "log") as (conn, scratchpad, living, worker):
        ids = _batch(conn, scratchpad)
        before = _database(conn, except_schedule=True)
        first = worker.run_consolidation()
        assert first["routing"]["summary"]["would_route"] == 10
        with mock.patch.object(fixture, "NOW", fixture.NOW + timedelta(days=4)):
            second = DreamConsolidator(conn, worker.archive_dir, llm).run_consolidation()
        assert _called(llm)[10:12] == ids[10:]
        assert second["routing"]["summary"]["model_calls"] == 10
        assert {row[1] for row in _schedule(conn).values()} == {"would_route"}
        assert _database(conn, except_schedule=True) == before
        assert not os.path.exists(worker.archive_dir)


def test_dry_run_before_and_after_real_attempts_does_not_advance_queue():
    for mode in ("log", "apply"):
        llm = fixture._LLM("" if mode == "apply" else fixture.LIBRARY)
        with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
            ids = _batch(conn, scratchpad)
            for expected in (ids[:10], ids[10:]):
                before = _database(conn)
                changes = conn.total_changes
                llm.calls.clear()
                preview = worker.run_consolidation(dry_run=True)
                assert preview["status"] == "dry_run" and _called(llm) == expected
                assert _database(conn) == before and changes == conn.total_changes
                llm.calls.clear()
                worker.run_consolidation()
                assert _called(llm) == expected
            assert not os.path.exists(worker.archive_dir)


def test_failure_backoff_wait_then_retry_and_archive_exactly_once():
    llm = fixture._LLM(failure=True)
    with fixture._env(llm) as (conn, scratchpad, living, worker):
        log_id = fixture._add(conn, scratchpad, fixture.SUBJECT)
        first = worker.run_consolidation()
        assert fixture._item(first, log_id)["reason"] == "model_failed"
        assert worker.run_consolidation()["routing"]["summary"]["model_calls"] == 0
        due = fixture.NOW
        for attempt in (1, 2):
            count, outcome, stamp = _schedule(conn)[log_id]
            assert (count, outcome) == (attempt, "model_failed")
            next_due = datetime.strptime(stamp, fixture.TIME_FORMAT).replace(tzinfo=timezone.utc)
            assert due < next_due <= due + timedelta(days=2)
            due = next_due
            with mock.patch.object(fixture, "NOW", due - timedelta(seconds=1)):
                waiting = worker.run_consolidation()
                item = fixture._item(waiting, log_id)
                assert item["reason"] == "model_retry_wait" and item["next_retry_at"] == stamp
                assert len(llm.calls) == attempt and _schedule(conn)[log_id] == (count, outcome, stamp)
            llm.failure = attempt == 1
            with mock.patch.object(fixture, "NOW", due):
                if not llm.failure:
                    before = _database(conn)
                    preview = worker.run_consolidation(dry_run=True)
                    assert preview["would_archive_logs"] == 1 and _database(conn) == before
                    assert not os.path.exists(worker.archive_dir)
                result = worker.run_consolidation()
                assert len(llm.calls) == (2 if llm.failure else 4)
        assert result["archived_logs"] == 1 and _schedule(conn) == {}
        with gzip.open(result["archive_file"], "rt", encoding="utf-8") as archive:
            source, = [json.loads(line) for line in archive]
            assert source["id"] == log_id and source["raw_text"] == fixture.SUBJECT
        assert worker.run_consolidation()["archived_logs"] == 0
        assert [fact["id"] for fact in fixture._facts(living, fixture.LIBRARY)] == [log_id]
        assert living.get_state(fixture.LIBRARY)["current_decision"] == "保持现有存储策略"


def test_body_catalog_and_mode_changes_require_fresh_confirmation():
    llm = fixture._LLM()
    with fixture._env(llm, "log") as (conn, scratchpad, living, worker):
        log_id = fixture._add(conn, scratchpad, fixture.SUBJECT)
        assert fixture._item(worker.run_consolidation(), log_id)["decision"] == "would_route"
        assert worker.run_consolidation()["routing"]["summary"]["model_calls"] == 0
        conn.execute("UPDATE scratchpad_log SET raw_text = '家用主机验收通过。' WHERE id = ?", (log_id,))
        conn.commit()
        assert fixture._item(worker.run_consolidation(), log_id)["reason"] == "model_candidate_mismatch"
        assert _schedule(conn)[log_id][:2] == (1, "model_candidate_mismatch")
        living.update_decision(fixture.OTHER, "备用工具", "保持现状", metadata={"aliases": ["新代号"]})
        llm.answer = json.dumps({"entity": fixture.DEVICE})
        assert fixture._item(worker.run_consolidation(), log_id)["decision"] == "would_route"
        assert "新代号" in llm.calls[-1][1] and len(llm.calls) == 3
        assert fixture._facts(living, fixture.DEVICE) == []
        with mock.patch.dict(os.environ, CORTEX_FACT_ROUTING="apply"):
            llm.answer = json.dumps({"entity": ""})
            assert fixture._item(worker.run_consolidation(), log_id)["reason"] == "model_unknown"
        assert len(llm.calls) == 4 and fixture._facts(living, fixture.DEVICE) == []


def test_gates_bypass_queue_and_deadline_creates_no_attempts():
    llm = fixture._LLM("")
    with fixture._env(llm) as (conn, scratchpad, living, worker):
        for card in (fixture.DEVICE, fixture.OTHER):
            living.update_decision(card, card, "保持现状", metadata={"aliases": ["shared"]})
        ids = _batch(conn, scratchpad)
        blocked = {
            fixture._add(conn, scratchpad, "proj:unknown 未知。"): "anchor_unknown",
            fixture._add(conn, scratchpad, "proj:shared 歧义。"): "anchor_ambiguous",
            fixture._add(conn, scratchpad, "proj:library 群聊。", scope="group"): "source_scope_group",
            fixture._add(conn, scratchpad, "FileBox 未知。", scope=None): "source_scope_unknown",
            fixture._add(conn, scratchpad, "FileBox 过时。", age=15): "stale",
            fixture._add(conn, scratchpad, "FileBox 错误。", created_at="bad"): "invalid_created_at",
        }
        with mock.patch.object(fixture.consolidator_module, "_MODEL_DEADLINE_SECONDS", 0):
            deadline = worker.run_consolidation()
            assert all(fixture._item(deadline, row)["reason"] == "model_deadline" for row in ids)
            assert not llm.calls and not _schedule(conn)
        first = worker.run_consolidation()
        assert set(_schedule(conn)) == set(ids[:10])
        assert all(fixture._item(first, row)["reason"] == reason for row, reason in blocked.items())
        conn.execute("UPDATE scratchpad_log SET raw_text = 'proj:library 已确认。' WHERE id = ?", (ids[0],))
        conn.commit()
        second = worker.run_consolidation()
        assert fixture._item(second, ids[0])["via"] == "anchor" and second["archived_logs"] == 1
        assert set(_schedule(conn)) == set(ids[1:]) and _called(llm) == ids


def test_source_and_catalog_are_rechecked_after_unlocked_model_call():
    for mode in ("log", "apply"):
        for edit in ("raw_text = '另一条内容'", "source_scope = 'group'", "expired_at = CURRENT_TIMESTAMP",
                     "created_at = 'bad'", "catalog"):
            llm = fixture._LLM()
            with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
                log_id = fixture._add(conn, scratchpad, fixture.SUBJECT)
                lock = threading.Lock()

                def edit_during_call(system, user):
                    assert not lock.locked() and not conn.in_transaction
                    with closing(init_db(conn.execute("PRAGMA database_list").fetchone()[2])) as other:
                        if edit == "catalog":
                            other.execute("UPDATE living_states SET display_name = '新名称' WHERE entity_id = ?",
                                          (fixture.OTHER,))
                        else:
                            other.execute(f"UPDATE scratchpad_log SET {edit} WHERE id = ?", (log_id,))
                        other.commit()
                    return llm.answer

                llm.chat = edit_during_call
                report = worker.run_consolidation(lock=lock)
                assert report["archived_logs"] == 0 and not os.path.exists(worker.archive_dir), edit
                assert conn.execute("SELECT id FROM scratchpad_log").fetchall() == [(log_id,)]
                assert fixture._facts(living, fixture.LIBRARY) == [] and not _schedule(conn)
                assert fixture._item(report, log_id)["decision"] == "deferred"


def test_time_limit_crossed_during_model_call_does_not_archive_or_retry():
    llm = fixture._LLM()
    with fixture._env(llm) as (conn, scratchpad, living, worker), mock.patch.object(fixture, "NOW", fixture.NOW):
        log_id = fixture._add(conn, scratchpad, fixture.SUBJECT, age=14)
        fixture.NOW += timedelta(days=1, seconds=-1)

        def advance_clock(system, user):
            fixture.NOW += timedelta(seconds=1)
            return llm.answer

        llm.chat = advance_clock
        report = worker.run_consolidation()
        assert report["archived_logs"] == 0 and report["routing"]["summary"]["model_calls"] == 1
        assert fixture._item(report, log_id)["reason"] == "stale" and not _schedule(conn)
        assert fixture._facts(living, fixture.LIBRARY) == []
        assert fixture._item(worker.run_consolidation(), log_id)["reason"] == "stale"


def test_concurrent_newer_result_wins():
    llm = fixture._LLM("")
    with fixture._env(llm, "log") as (conn, scratchpad, living, worker):
        log_id = fixture._add(conn, scratchpad, fixture.SUBJECT)

        def concurrent_result(system, user):
            with closing(init_db(conn.execute("PRAGMA database_list").fetchone()[2])) as other:
                DreamConsolidator(other, worker.archive_dir, fixture._LLM()).run_consolidation()
            return llm.answer

        llm.chat = concurrent_result
        result = worker.run_consolidation()
        assert fixture._item(result, log_id)["decision"] == "deferred"
        assert _schedule(conn)[log_id][:2] == (1, "would_route")


def test_archive_error_and_interrupt_roll_back_queue_and_release_worker():
    with fixture._env(fixture._LLM("")) as (conn, scratchpad, living, worker):
        pending = fixture._add(conn, scratchpad, fixture.SUBJECT)
        fixture._add(conn, scratchpad, "proj:library 本地锚点。")
        before = _database(conn)
        for error in (OSError, KeyboardInterrupt):
            with mock.patch.object(worker, "_write_archive", side_effect=error):
                try:
                    worker.run_consolidation()
                except error:
                    pass
                else:
                    raise AssertionError("archive failure must propagate")
            assert not conn.in_transaction and _database(conn) == before
        assert worker.run_consolidation()["archived_logs"] == 1
        assert _schedule(conn)[pending][:2] == (1, "model_unknown")


def test_card_changed_rotates_after_reopen_and_retries_fresh():
    with fixture._env() as (conn, scratchpad, living, worker):
        ids = _batch(conn, scratchpad)
        path = conn.execute("PRAGMA database_list").fetchone()[2]
        conn.close()
        rounds, states = [], []
        for day in range(3):
            with (closing(init_db(path)) as current, closing(init_db(path)) as other,
                  mock.patch.object(fixture, "NOW", fixture.NOW + timedelta(days=day))):
                llm = fixture._LLM()
                decision = f"并发定案 {day}"

                def change_card(system, user):
                    if not llm.calls:
                        other.execute("UPDATE living_states SET current_decision = ?, version = version + 1 "
                                      "WHERE entity_id = ?", (decision, fixture.LIBRARY))
                        other.commit()
                    llm.calls.append((system, user))
                    return llm.answer

                llm.chat = change_card
                active = DreamConsolidator(current, worker.archive_dir, llm)
                report = active.run_consolidation()
                assert report["archived_logs"] == 0 and not os.path.exists(worker.archive_dir)
                assert report["routing"]["summary"]["pending_reasons"] == {"model_cap": 2}
                assert report["routing"]["summary"]["deferred"] == 10
                assert all(fixture._item(report, row)["reason"] == "card_changed" for row in _called(llm))
                assert active.living.get_state(fixture.LIBRARY)["current_decision"] == decision
                assert fixture._facts(active.living, fixture.LIBRARY) == []
                rounds.append(_called(llm))
                states.append(_schedule(current))
        assert rounds[0] == ids[:10] and rounds[1][:2] == ids[10:], rounds
        assert set(states[0]) == set(ids[:10]) and set(states[1]) == set(ids)
        assert all(row[1] == "card_changed" for state in states for row in state.values())
        assert [sum(row[0] for row in state.values()) for state in states] == [10, 20, 30]
        with closing(init_db(path)) as current, mock.patch.object(fixture, "NOW", fixture.NOW + timedelta(days=2)):
            fresh = fixture._LLM()
            active = DreamConsolidator(current, worker.archive_dir, fresh)
            assert active.run_consolidation()["archived_logs"] == 10
            assert active.run_consolidation()["archived_logs"] == 2
            assert sorted(_called(fresh)) == ids and not _schedule(current)
            assert active.living.get_state(fixture.LIBRARY)["current_decision"] == decision
            assert sorted(fact["id"] for fact in fixture._facts(active.living, fixture.LIBRARY)) == ids


def test_conflict_does_not_inflate_the_next_failure_backoff():
    llm = fixture._LLM()
    with fixture._env(llm) as (conn, scratchpad, living, worker):
        row = fixture._add(conn, scratchpad, fixture.SUBJECT)

        def conflict(system, user):
            with closing(init_db(conn.execute("PRAGMA database_list").fetchone()[2])) as other:
                other.execute("UPDATE living_states SET version = version + 1 WHERE entity_id = ?", (fixture.LIBRARY,))
                other.commit()
            return llm.answer

        with mock.patch.object(llm, "chat", side_effect=conflict):
            assert fixture._item(worker.run_consolidation(), row)["reason"] == "card_changed"
        llm.failure = True
        start = fixture.NOW
        for count, elapsed, due in ((2, 0, 6), (3, 6, 18)):
            with mock.patch.object(fixture, "NOW", start + timedelta(hours=elapsed)):
                assert fixture._item(worker.run_consolidation(), row)["reason"] == "model_failed"
                expected = (start + timedelta(hours=due)).strftime(fixture.TIME_FORMAT)
                assert _schedule(conn)[row] == (count, "model_failed", expected)


def _archive_ids(report):
    with gzip.open(report["archive_file"], "rt", encoding="utf-8") as archive:
        return [json.loads(line)["id"] for line in archive]


def test_same_timestamp_facts_and_archive_do_not_follow_call_order():
    llm = fixture._LLM("")
    with fixture._env(llm) as (conn, scratchpad, living, worker):
        ids = _batch(conn, scratchpad)
        worker.run_consolidation()
        assert _called(llm) == ids[:10]
        llm.answer = fixture._LLM().answer
        with mock.patch.object(fixture, "NOW", fixture.NOW + timedelta(hours=7)):
            report = worker.run_consolidation()
        expected = ids[:8] + ids[10:]
        assert _called(llm)[10:] == ids[10:] + ids[:8]
        assert [row[0] for row in conn.execute("SELECT id FROM scratchpad_log ORDER BY id")] == ids[8:10]
        assert set(_schedule(conn)) == set(ids[8:10])
        facts = [fact["id"] for fact in fixture._facts(living, fixture.LIBRARY)]
        assert (facts, _archive_ids(report)) == (expected, expected)


def test_mixed_anchors_sort_only_new_facts_and_handle_non_string_dates():
    llm = fixture._LLM(failure=True)
    with fixture._env(llm) as (conn, scratchpad, living, worker):
        fixture._add(conn, scratchpad, "proj:library 已有事实。")
        worker.run_consolidation()
        history = fixture._facts(living, fixture.LIBRARY)
        old = fixture._add(conn, scratchpad, fixture.SUBJECT, age=4)
        worker.run_consolidation()
        recent = fixture._add(conn, scratchpad, "FileBox 新增约定。", age=1)
        middle = fixture._add(conn, scratchpad, "proj:library 保持现状。", age=2)
        tied = fixture._add(conn, scratchpad, "proj:library 同时新增。", age=1)
        invalid = [fixture._add(conn, scratchpad, f"proj:library 异常日期{index}。", created_at=stamp)
                   for index, stamp in enumerate((None, 1234, 1.5))]
        llm.failure = False
        with mock.patch.object(fixture, "NOW", fixture.NOW + timedelta(hours=7)):
            before = _database(conn)
            preview = worker.run_consolidation(dry_run=True)
            assert _database(conn) == before
            report = worker.run_consolidation()
        expected = invalid + [old, middle, recent, tied]
        assert "新增约定" in llm.calls[-2][1] and fixture.SUBJECT in llm.calls[-1][1]
        assert preview["changes"][0]["folded_log_ids"] == expected
        facts = fixture._facts(living, fixture.LIBRARY)
        assert facts[:1] == history and [fact["id"] for fact in facts[1:]] == expected
        assert _archive_ids(report) == expected


def test_conflict_only_records_still_valid_attempts_without_overwriting_newer_progress():
    llm = fixture._LLM()
    with fixture._env(llm) as (conn, scratchpad, living, worker):
        valid, edited, removed, newer = _batch(conn, scratchpad, count=4)
        anchor = fixture._add(conn, scratchpad, "proj:library 已确认。")
        path = conn.execute("PRAGMA database_list").fetchone()[2]

        def concurrent_changes(system, user):
            if not llm.calls:
                with closing(init_db(path)) as other:
                    other.execute("UPDATE living_states SET version = version + 1 WHERE entity_id = ?",
                                  (fixture.LIBRARY,))
                    other.execute("UPDATE scratchpad_log SET raw_text = '已修改' WHERE id = ?", (edited,))
                    other.execute("DELETE FROM scratchpad_log WHERE id = ?", (removed,))
                    other.execute("INSERT INTO scratchpad_routing VALUES (?, 'newer', 3, 'model_unknown', "
                                  "'2026-12-20 12:00:00', '2026-12-21 12:00:00')", (newer,))
                    other.commit()
            llm.calls.append((system, user))
            return llm.answer

        llm.chat = concurrent_changes
        report = worker.run_consolidation()
        assert report["archived_logs"] == 0 and not fixture._facts(living, fixture.LIBRARY)
        assert not fixture._item(report, anchor)["model_attempted"]
        state = _schedule(conn)
        assert state[newer] == (3, "model_unknown", "2026-12-21 12:00:00")
        assert set(state) == {valid, newer} and state[valid][:2] == (1, "card_changed")


if __name__ == "__main__":
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_") and callable(value)]
    for test in tests:
        test()
    print(f"Issue #133 routing: {len(tests)} tests passed")
