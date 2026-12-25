"""Issue #141: unanchored model-routed facts require independent subject evidence."""
import gzip
import json
import os
from contextlib import closing
from datetime import timedelta
from unittest import mock

from baize.core.consolidator import DreamConsolidator
from baize.storage.db import init_db
from tests import test_issue130_explicit_subject_routing as fixture

LIBRARY = fixture.LIBRARY
DEVICE = fixture.DEVICE
OTHER = fixture.OTHER
TIME_FORMAT = fixture.TIME_FORMAT
NO_EVIDENCE = "model_no_subject_evidence"


def _schedule(conn):
    return {row[0]: row[1:] for row in conn.execute(
        "SELECT log_id, attempts, last_outcome, last_attempt_at, next_retry_at FROM scratchpad_routing"
    )}


def _database(conn):
    return list(conn.iterdump())


def _assert_no_write(conn, living, report, log_id, reason):
    item = fixture._item(report, log_id)
    assert item["decision"] == "pending" and item["reason"] == reason, item
    assert item["target"] is None and item["via"] is None
    assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (log_id,)).fetchone() == (log_id,)
    assert all(fixture._facts(living, entity) == [] for entity in (LIBRARY, DEVICE, OTHER))
    assert report["archived_logs"] == 0 and report["archive_file"] is None


def test_zero_name_candidates_with_model_guess_fail_closed_in_log_and_apply():
    for mode in ("log", "apply"):
        for text in ("RiverLab 的缩略图生成已完成。", "这台双网口主机的验收已完成。"):
            llm = fixture._LLM(LIBRARY)
            with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
                log_id = fixture._add(conn, scratchpad, text, age=1)
                report = worker.run_consolidation()
                item = fixture._item(report, log_id)
                assert item["name_result"] == "no_match" and item["scores"] == []
                assert item["model_attempted"] is True and item["model_answer"] == LIBRARY
                assert len(llm.calls) == 1
                _assert_no_write(conn, living, report, log_id, NO_EVIDENCE)
                assert not os.path.exists(worker.archive_dir)


def test_true_name_candidate_with_consistent_model_is_preserved():
    for mode, expected in (("log", "would_route"), ("apply", "written")):
        llm = fixture._LLM(LIBRARY)
        with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
            log_id = fixture._add(conn, scratchpad, "FileBox 的缩略图生成已完成。", age=1)
            report = worker.run_consolidation()
            item = fixture._item(report, log_id)
            assert item["decision"] == expected and item["via"] == "model"
            assert item["target"] == LIBRARY and item["name_result"] == "candidate"
            assert item["scores"][0] == [LIBRARY, 7] and len(llm.calls) == 1
            if mode == "apply":
                assert [fact["id"] for fact in fixture._facts(living, LIBRARY)] == [log_id]
                assert report["archived_logs"] == 1
            else:
                assert fixture._facts(living, LIBRARY) == []
                assert report["archived_logs"] == 0 and not os.path.exists(worker.archive_dir)


def test_ambiguous_subject_candidates_accept_a_consistent_model_choice():
    text = "FileBox 与家用主机都已完成联调。"
    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, worker):
        log_id = fixture._add(conn, scratchpad, text, age=1)
        report = worker.run_consolidation()
        item = fixture._item(report, log_id)
        assert item["name_result"] == "ambiguous" and item["decision"] == "written"
        assert item["target"] == LIBRARY and item["via"] == "model"
        assert [fact["id"] for fact in fixture._facts(living, LIBRARY)] == [log_id]


def test_missing_failed_or_empty_model_answers_still_keep_the_draft():
    text = "FileBox 的附件上传大小已限制为 20 MB。"

    def make_llm(label):
        if label == "missing":
            return None
        if label == "empty":
            return fixture._LLM("")
        if label == "wrong_key":
            llm = fixture._LLM("")
            llm.answer = json.dumps({"card": LIBRARY})
            return llm
        return fixture._LLM(failure=True)

    for label, reason in (
        ("missing", "no_system2"), ("failed", "model_failed"), ("empty", "model_unknown"),
        ("wrong_key", "model_unknown"),
    ):
        for mode in ("log", "apply"):
            llm = make_llm(label)
            with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
                log_id = fixture._add(conn, scratchpad, text, age=1)
                report = worker.run_consolidation()
                _assert_no_write(conn, living, report, log_id, reason)
                if llm is not None:
                    assert len(llm.calls) == 1
    llm = fixture._LLM("")
    with fixture._env(llm, "apply") as (conn, scratchpad, living, worker):
        log_id = fixture._add(conn, scratchpad, "RiverLab 的缩略图生成已完成。", age=1)
        report = worker.run_consolidation()
        _assert_no_write(conn, living, report, log_id, "model_unknown")


def test_legal_leading_anchor_still_bypasses_the_subject_evidence_gate():
    llm = fixture._LLM(DEVICE)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, worker):
        known = fixture._add(conn, scratchpad, "proj:library 的缩略图生成已完成。", age=15)
        unknown = fixture._add(conn, scratchpad, "proj:missing 的缩略图生成已完成。", age=1)
        report = worker.run_consolidation()
        item = fixture._item(report, known)
        assert item["decision"] == "written" and item["via"] == "anchor" and item["target"] == LIBRARY
        assert [fact["id"] for fact in fixture._facts(living, LIBRARY)] == [known]
        assert fixture._item(report, unknown)["reason"] == "anchor_unknown"
        assert fixture._item(report, unknown)["decision"] == "pending"
        assert llm.calls == []


def test_incidental_attachment_or_context_mentions_never_license_a_write():
    suffixes = (
        "附件存放于 FileBox。",
        "附件是 FileBox。",
        "备份路径为 FileBox/hosts。",
        "附件路径 FileBox/hosts。",
        "依赖清单包含 FileBox。",
        "工具清单仅列出 FileBox 供归档。",
        "工具名 FileBox。",
        "参考 FileBox 的报告。",
        "上下文提到 FileBox。",
        "与 FileBox 对比后的结论。",
    )
    for mode in ("log", "apply"):
        for suffix in suffixes:
            for prefix in ("另一台设备的验收已完成。", "RiverLab 的缩略图生成已完成。"):
                llm = fixture._LLM(LIBRARY)
                with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
                    log_id = fixture._add(conn, scratchpad, prefix + suffix, age=1)
                    report = worker.run_consolidation()
                    assert fixture._item(report, log_id)["model_answer"] == LIBRARY
                    _assert_no_write(conn, living, report, log_id, NO_EVIDENCE)
                    assert not os.path.exists(worker.archive_dir)


def test_incidental_mention_cannot_override_the_real_subject_candidate():
    text = "家用主机验收完成,双网卡已验证。附件存放于 FileBox。"
    for mode in ("log", "apply"):
        llm = fixture._LLM(LIBRARY)
        with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
            log_id = fixture._add(conn, scratchpad, text, age=1)
            report = worker.run_consolidation()
            item = fixture._item(report, log_id)
            assert item["decision"] == "pending" and item["target"] is None
            assert item["reason"] == "model_candidate_mismatch"
            _assert_no_write(conn, living, report, log_id, "model_candidate_mismatch")


def test_incidental_mentions_do_not_erase_a_genuine_subject_mention():
    text = "FileBox 的缩略图生成已完成。附件存放于 FileBox。"
    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, worker):
        log_id = fixture._add(conn, scratchpad, text, age=1)
        report = worker.run_consolidation()
        item = fixture._item(report, log_id)
        assert item["decision"] == "written" and item["target"] == LIBRARY
        assert [fact["id"] for fact in fixture._facts(living, LIBRARY)] == [log_id]


def test_evidence_gate_respects_dry_run_retry_rotation_and_log_isolation():
    for mode in ("log", "apply"):
        llm = fixture._LLM(LIBRARY)
        with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
            log_id = fixture._add(conn, scratchpad, "RiverLab 的缩略图生成已完成。", age=1)
            before = _database(conn)
            preview = worker.run_consolidation(dry_run=True)
            item = fixture._item(preview, log_id)
            assert preview["status"] == "dry_run" and item["reason"] == NO_EVIDENCE
            assert item["decision"] == "pending" and _database(conn) == before
            assert _schedule(conn) == {} and not os.path.exists(worker.archive_dir)

            first = worker.run_consolidation()
            now = fixture.NOW.strftime(TIME_FORMAT)
            assert fixture._item(first, log_id)["reason"] == NO_EVIDENCE
            row = _schedule(conn)[log_id]
            assert row[0] == 1 and row[1] == NO_EVIDENCE and row[2] == now
            assert row[3] > now
            assert len(llm.calls) == 2

            waiting = worker.run_consolidation()
            assert fixture._item(waiting, log_id)["reason"] == "model_retry_wait"
            assert _schedule(conn)[log_id] == row and len(llm.calls) == 2

            path = conn.execute("PRAGMA database_list").fetchone()[2]
            conn.close()
            with closing(init_db(path)) as reopened, mock.patch.object(
                fixture, "NOW", fixture.NOW + timedelta(days=1)
            ):
                fresh_llm = fixture._LLM(LIBRARY)
                fresh = DreamConsolidator(reopened, worker.archive_dir, fresh_llm)
                rotated = fresh.run_consolidation()
                assert fixture._item(rotated, log_id)["reason"] == NO_EVIDENCE
                assert len(fresh_llm.calls) == 1
                state = _schedule(reopened)
                assert state[log_id][0] == 2 and state[log_id][1] == NO_EVIDENCE
                assert fixture._facts(fresh.living, LIBRARY) == []


def test_log_suggestions_stay_isolated_from_later_anchor_write():
    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "log") as (conn, scratchpad, living, worker):
        blocked = fixture._add(conn, scratchpad, "RiverLab 的缩略图生成已完成。", age=2)
        anchored = fixture._add(conn, scratchpad, "proj:library 的缩略图生成已完成。", age=1)
        report = worker.run_consolidation()
        assert fixture._item(report, blocked)["decision"] == "pending"
        assert fixture._item(report, blocked)["reason"] == NO_EVIDENCE
        assert fixture._item(report, anchored)["decision"] == "written"
        assert fixture._item(report, anchored)["via"] == "anchor"
        assert [fact["id"] for fact in fixture._facts(living, LIBRARY)] == [anchored]
        assert report["archived_logs"] == 1


def test_conflict_guard_and_explicit_supersedes_keep_working_with_evidence():
    from baize.core.supersession import supersede

    old_text = "FileBox 的附件上传大小已限制为 20 MB。"
    new_text = "FileBox 的附件上传大小已限制为 50 MB。"
    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, worker):
        old = fixture._add(conn, scratchpad, old_text, age=2)
        assert worker.run_consolidation()["archived_logs"] == 1
        new = fixture._add(conn, scratchpad, new_text, age=1)
        report = worker.run_consolidation()
        item = fixture._item(report, new)
        assert item["decision"] == "pending" and item["reason"] == "attribute_conflict"
        assert [fact["id"] for fact in fixture._facts(living, LIBRARY)] == [old]
        conn.execute("UPDATE scratchpad_log SET supersedes_id = ? WHERE id = ?", (old, new))
        conn.commit()
        report = worker.run_consolidation()
        assert fixture._item(report, new)["decision"] == "written"
        assert [fact["id"] for fact in fixture._facts(living, LIBRARY)] == [new]

    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, worker):
        first = fixture._add(conn, scratchpad, old_text, age=2)
        second = fixture._add(conn, scratchpad, new_text, age=1)
        supersede(conn, "scratchpad_log", second, first)
        report = worker.run_consolidation()
        assert fixture._item(report, first)["decision"] == "superseded"
        assert fixture._item(report, second)["decision"] == "written"
        assert [fact["id"] for fact in fixture._facts(living, LIBRARY)] == [second]


class _CandidateLLM:
    def __init__(self):
        self.calls = []

    def chat(self, system, user):
        self.calls.append((system, user))
        if "记忆核实器" in system:
            return json.dumps({"is_fact": True, "entity": LIBRARY}, ensure_ascii=False)
        return json.dumps({"entity": LIBRARY}, ensure_ascii=False)


def test_explicit_facts_are_still_accepted_before_candidates_and_keep_order():
    old_text = "FileBox 的附件上传大小已限制为 20 MB。"
    new_text = "FileBox 的附件上传大小已限制为 50 MB。"
    llm = _CandidateLLM()
    with fixture._env(llm, "apply") as (conn, scratchpad, living, worker):
        explicit = fixture._add(conn, scratchpad, old_text, age=2)
        candidate = scratchpad.append_log("s", "user", new_text, source_scope="dm")
        scratchpad.mark_judged(candidate, "candidate", 0.9, "batch_judge", None)
        conn.execute(
            "UPDATE scratchpad_log SET created_at = ? WHERE id = ?",
            ((fixture.NOW - timedelta(days=1)).strftime(TIME_FORMAT), candidate),
        )
        conn.commit()
        report = worker.run_consolidation()
        assert fixture._item(report, explicit)["decision"] == "written"
        assert fixture._item(report, candidate)["decision"] == "pending"
        assert fixture._item(report, candidate)["reason"] == "attribute_conflict"
        assert [fact["id"] for fact in fixture._facts(living, LIBRARY)] == [explicit]
        assert report["archived_logs"] == 1
        with gzip.open(report["archive_file"], "rt", encoding="utf-8") as archive:
            assert [json.loads(line)["id"] for line in archive] == [explicit]


if __name__ == "__main__":
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_") and callable(value)]
    for test in tests:
        test()
    print(f"Issue #141 subject evidence: {len(tests)} tests passed")
