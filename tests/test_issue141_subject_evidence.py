"""Issue #141: unanchored model-routed facts require independent subject evidence."""
import gzip
import json
import os
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest import mock

from baize.core.consolidator import DreamConsolidator
from baize.core.fact_router import subject_name_evidence
from baize.storage.db import init_db
from tests import test_issue130_explicit_subject_routing as fixture

LIBRARY = fixture.LIBRARY
DEVICE = fixture.DEVICE
OTHER = fixture.OTHER
TIME_FORMAT = fixture.TIME_FORMAT
NO_EVIDENCE = "model_no_subject_evidence"
NAMES = {LIBRARY: ["资料存储", "FileBox"], DEVICE: ["家用主机"], OTHER: ["备用工具"]}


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


def test_r2_review_counterexamples_fail_closed_and_positive_subject_survives():
    blocked = (
        "RiverLab 的缩略图生成已完成。FileBox 仅用于存放附件。",
        "RiverLab 已完成验收。FileBox 仅在历史回顾中被引用。",
    )
    for mode in ("log", "apply"):
        for text in blocked:
            llm = fixture._LLM(LIBRARY)
            with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
                log_id = fixture._add(conn, scratchpad, text, age=1)
                report = worker.run_consolidation()
                item = fixture._item(report, log_id)
                assert item["model_attempted"] is True and item["model_answer"] == LIBRARY
                _assert_no_write(conn, living, report, log_id, NO_EVIDENCE)
                assert report["archived_logs"] == 0 and not os.path.exists(worker.archive_dir)

    positive = "FileBox 的缩略图生成已完成。附件存放于 FileBox。"
    for mode, expected in (("log", "would_route"), ("apply", "written")):
        llm = fixture._LLM(LIBRARY)
        with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
            log_id = fixture._add(conn, scratchpad, positive, age=1)
            report = worker.run_consolidation()
            item = fixture._item(report, log_id)
            assert item["decision"] == expected and item["via"] == "model" and item["target"] == LIBRARY
            if mode == "apply":
                assert [fact["id"] for fact in fixture._facts(living, LIBRARY)] == [log_id]
                assert report["archived_logs"] == 1
            else:
                assert fixture._facts(living, LIBRARY) == [] and report["archived_logs"] == 0


def test_r2_subject_name_evidence_rejects_non_subject_roles_and_keeps_aliases():
    for text in (
        "FileBox 附件存放于 FileBox。",
        "另一台设备的验收已完成。FileBox 附件存放于 FileBox。",
        "FileBox 历史方案回顾中提到该卡。",
        "RiverLab 的缩略图生成已完成。FileBox 仅用于存放附件。",
        "RiverLab 已完成验收。FileBox 仅在历史回顾中被引用。",
    ):
        assert subject_name_evidence(text, NAMES) == [], text
    assert subject_name_evidence("FileBox 的缩略图生成已完成。附件存放于 FileBox。", NAMES) == [(LIBRARY, 7)]
    assert subject_name_evidence("资料存储的缩略图生成已完成。", NAMES) == [(LIBRARY, 4)]
    alias_names = {"proj:beta": ["贝塔路由网关", "ZetaPanel"]}
    assert subject_name_evidence("ZetaPanel 的缩略图生成已完成。", alias_names) == [("proj:beta", 9)]


def test_r2_postpositive_reference_tool_and_storage_roles_fail_closed():
    roles = (
        "FileBox 仅用于存放附件。",
        "FileBox 仅在历史回顾中被引用。",
        "FileBox 历史方案回顾中提到该卡。",
        "FileBox 的旧方案回顾中被提到。",
        "FileBox 作为归档工具保存了报告。",
        "FileBox 仅作缓存工具。",
        "FileBox 用于暂存附件。",
        "FileBox 被旧记录引用。",
        "FileBox 在历史回顾里被提及。",
        "FileBox 的历史文档中提到该卡。",
        "FileBox 临时目录用于暂存。",
        "FileBox 相关附件已清理。",
        "FileBox 相关附件存放于 FileBox。",
        "FileBox 附件存放于 FileBox。",
        "FileBox 是归档工具。",
    )
    for role in roles:
        text = "RiverLab 已完成验收。" + role
        assert subject_name_evidence(text, NAMES) == [], text
        for mode in ("log", "apply"):
            llm = fixture._LLM(LIBRARY)
            with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
                log_id = fixture._add(conn, scratchpad, text, age=1)
                report = worker.run_consolidation()
                assert fixture._item(report, log_id)["model_answer"] == LIBRARY
                _assert_no_write(conn, living, report, log_id, NO_EVIDENCE)
                assert not os.path.exists(worker.archive_dir)


def test_r2_clear_subject_display_name_and_alias_positives_are_preserved():
    cases = (
        ("FileBox 的缩略图生成已完成。", LIBRARY),
        ("资料存储的缩略图生成已完成。", LIBRARY),
        ("备用工具的缩略图生成已完成。", OTHER),
    )
    for mode, expected in (("log", "would_route"), ("apply", "written")):
        for text, target in cases:
            llm = fixture._LLM(target)
            with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
                log_id = fixture._add(conn, scratchpad, text, age=1)
                report = worker.run_consolidation()
                item = fixture._item(report, log_id)
                assert item["decision"] == expected and item["via"] == "model" and item["target"] == target
                if mode == "apply":
                    assert [fact["id"] for fact in fixture._facts(living, target)] == [log_id]
                else:
                    assert fixture._facts(living, target) == []


def test_r2_evidence_deficiency_records_progress_without_cooldown_and_dry_run():
    for mode in ("log", "apply"):
        llm = fixture._LLM(LIBRARY)
        with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
            log_id = fixture._add(conn, scratchpad, "RiverLab 的缩略图生成已完成。", age=1)
            now = fixture.NOW.strftime(TIME_FORMAT)
            before = _database(conn)
            preview = worker.run_consolidation(dry_run=True)
            item = fixture._item(preview, log_id)
            assert preview["status"] == "dry_run" and item["reason"] == NO_EVIDENCE
            assert item["decision"] == "pending" and item["model_attempted"] is True
            assert _database(conn) == before and _schedule(conn) == {}
            assert len(llm.calls) == 1 and not os.path.exists(worker.archive_dir)

            first = worker.run_consolidation()
            assert fixture._item(first, log_id)["reason"] == NO_EVIDENCE
            assert _schedule(conn)[log_id] == (1, NO_EVIDENCE, now, now)
            assert len(llm.calls) == 2 and not os.path.exists(worker.archive_dir)

            second = worker.run_consolidation()
            second_item = fixture._item(second, log_id)
            assert second_item["reason"] == NO_EVIDENCE and second_item["model_attempted"] is True
            assert len(llm.calls) == 3
            assert _schedule(conn)[log_id] == (2, NO_EVIDENCE, now, now)

            snapshot = _database(conn)
            again = worker.run_consolidation(dry_run=True)
            assert fixture._item(again, log_id)["reason"] == NO_EVIDENCE
            assert len(llm.calls) == 4 and _database(conn) == snapshot
            assert _schedule(conn)[log_id] == (2, NO_EVIDENCE, now, now)


def test_r2_true_failure_outcomes_keep_original_backoff_semantics():
    cases = (
        (lambda: fixture._LLM(failure=True), "model_failed"),
        (lambda: fixture._LLM(""), "model_unknown"),
        (lambda: fixture._LLM(DEVICE), "model_candidate_mismatch"),
    )
    for make_llm, reason in cases:
        llm = make_llm()
        with fixture._env(llm, "apply") as (conn, scratchpad, living, worker):
            log_id = fixture._add(conn, scratchpad, "FileBox 的缩略图生成已完成。", age=1)
            report = worker.run_consolidation()
            assert fixture._item(report, log_id)["reason"] == reason
            now = fixture.NOW
            row = _schedule(conn)[log_id]
            assert row[0] == 1 and row[1] == reason and row[2] == now.strftime(TIME_FORMAT)
            due = datetime.strptime(row[3], TIME_FORMAT).replace(tzinfo=timezone.utc)
            assert due == now + timedelta(hours=6), (reason, row)
            calls = len(llm.calls)
            waiting = worker.run_consolidation()
            assert fixture._item(waiting, log_id)["reason"] == "model_retry_wait"
            assert len(llm.calls) == calls


def test_r2_evidence_deficiency_rotates_fairly_across_connections():
    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "log") as (conn, scratchpad, living, worker):
        texts = {fixture._add(conn, scratchpad, f"RiverLab 的第{n}项验收已完成。", age=1):
                 f"RiverLab 的第{n}项验收已完成。" for n in range(1, 13)}
        ids = list(texts)
        now = fixture.NOW.strftime(TIME_FORMAT)
        first = worker.run_consolidation()
        called = [next(i for i, text in texts.items() if text in user) for _, user in llm.calls]
        assert called == ids[:10]
        assert first["routing"]["summary"]["pending_reasons"] == {NO_EVIDENCE: 10, "model_cap": 2}
        state = _schedule(conn)
        assert set(state) == set(ids[:10])
        assert all(state[i] == (1, NO_EVIDENCE, now, now) for i in ids[:10])
        assert first["archived_logs"] == 0 and not os.path.exists(worker.archive_dir)

        path = conn.execute("PRAGMA database_list").fetchone()[2]
        conn.close()
        with closing(init_db(path)) as reopened, mock.patch.object(fixture, "NOW", fixture.NOW):
            fresh_llm = fixture._LLM(LIBRARY)
            fresh = DreamConsolidator(reopened, worker.archive_dir, fresh_llm)
            second = fresh.run_consolidation()
            called_again = [next(i for i, text in texts.items() if text in user) for _, user in fresh_llm.calls]
            assert called_again == ids[10:] + ids[:8]
            assert second["routing"]["summary"]["pending_reasons"] == {NO_EVIDENCE: 10, "model_cap": 2}
            state = _schedule(reopened)
            assert state[ids[10]] == (1, NO_EVIDENCE, now, now)
            assert state[ids[7]] == (2, NO_EVIDENCE, now, now)
            assert state[ids[8]] == (1, NO_EVIDENCE, now, now)
            assert fixture._facts(fresh.living, LIBRARY) == []
            assert second["archived_logs"] == 0 and not os.path.exists(worker.archive_dir)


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


def test_r3_field_boundaries_newlines_and_full_half_width_pairs():
    labels = ("附件路径", "备份路径", "参考文档", "引用")
    separators = ("：", ":", "：\n", ": \n", "\r\n", "：\r\n")
    values = ("FileBox/hosts", "FileBox 的旧版指南", "FileBox 的缩略图生成已完成", "FileBox：缩略图生成已完成")
    for label in labels:
        for separator in separators:
            for value in values:
                text = f"RiverLab 已完成验收。{label}{separator}{value}。"
                assert subject_name_evidence(text, NAMES) == [], repr(text)
    for path_text in (
        "FileBox/hosts。", "FileBox/hosts 已更新。", "FileBox／hosts。", "FileBox\\hosts。", "FileBox.txt 已生成。",
    ):
        assert subject_name_evidence(path_text, NAMES) == [], path_text
    positives = (
        "FileBox：缩略图生成已完成。",
        "FileBox: 缩略图生成已完成。",
        "FileBox：\n缩略图生成已完成。",
        "FileBox:\r\n缩略图生成已完成。",
        "资料存储：缩略图生成已完成。",
        "资料存储: 缩略图生成已完成。",
        "FileBox 附件上传大小限制 20 MB。",
        "FileBox 的附件上传大小限制 20 MB。",
        "FileBox 的缩略图生成已完成。附件存放于 FileBox。",
    )
    for text in positives:
        assert subject_name_evidence(text, NAMES), repr(text)


def test_r3_field_values_and_nested_titles_fail_closed_in_log_and_apply():
    blocked = (
        "RiverLab 已完成验收。附件路径：FileBox/hosts。",
        "RiverLab 已完成验收。附件路径: FileBox/hosts。",
        "RiverLab 已完成验收。备份路径：\nFileBox/hosts。",
        "RiverLab 已完成验收。参考文档：FileBox 的旧版指南。",
        "RiverLab 已完成验收。引用：FileBox 的缩略图生成已完成。",
        "RiverLab 已完成验收。引用：FileBox：缩略图生成已完成。",
        "RiverLab 已完成验收。附件路径 FileBox/hosts。",
        "RiverLab 已完成验收。FileBox/hosts 已更新。",
    )
    for mode in ("log", "apply"):
        for text in blocked:
            llm = fixture._LLM(LIBRARY)
            with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
                log_id = fixture._add(conn, scratchpad, text, age=1)
                report = worker.run_consolidation()
                item = fixture._item(report, log_id)
                assert item["model_attempted"] is True and item["model_answer"] == LIBRARY
                _assert_no_write(conn, living, report, log_id, NO_EVIDENCE)
                assert report["archived_logs"] == 0 and not os.path.exists(worker.archive_dir)


def test_r3_titles_and_with_or_without_de_attributes_are_positive():
    positives = (
        "FileBox：缩略图生成已完成。",
        "FileBox: 缩略图生成已完成。",
        "FileBox：\n缩略图生成已完成。",
        "资料存储：缩略图生成已完成。",
        "FileBox 附件上传大小限制 20 MB。",
        "FileBox 的附件上传大小限制 20 MB。",
    )
    for mode, expected in (("log", "would_route"), ("apply", "written")):
        for text in positives:
            llm = fixture._LLM(LIBRARY)
            with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
                log_id = fixture._add(conn, scratchpad, text, age=1)
                report = worker.run_consolidation()
                item = fixture._item(report, log_id)
                assert item["decision"] == expected and item["via"] == "model" and item["target"] == LIBRARY
                if mode == "apply":
                    assert [fact["id"] for fact in fixture._facts(living, LIBRARY)] == [log_id]
                else:
                    assert fixture._facts(living, LIBRARY) == []


def test_r3_with_or_without_de_attribute_conflicts_share_the_same_guard():
    pairs = (
        ("FileBox 附件上传大小限制 20 MB。", "FileBox 的附件上传大小限制 50 MB。"),
        ("FileBox 的附件上传大小限制 20 MB。", "FileBox 附件上传大小限制 50 MB。"),
    )
    for old_text, new_text in pairs:
        llm = fixture._LLM(LIBRARY)
        with fixture._env(llm, "apply") as (conn, scratchpad, living, worker):
            old = fixture._add(conn, scratchpad, old_text, age=2)
            first = worker.run_consolidation()
            assert first["archived_logs"] == 1
            assert [fact["id"] for fact in fixture._facts(living, LIBRARY)] == [old]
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


def test_r4_restored_r2_counterexample_and_no_de_attribute_positive_pair():
    negative = "FileBox 相关附件已清理。"
    positive = "FileBox 附件上传大小限制 20 MB。"
    assert subject_name_evidence(negative, NAMES) == []
    assert subject_name_evidence(positive, NAMES) == [(LIBRARY, 7)]
    for mode, expected in (("log", "would_route"), ("apply", "written")):
        for text, should_write in (("RiverLab 已完成验收。" + negative, False), (positive, True)):
            llm = fixture._LLM(LIBRARY)
            with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
                log_id = fixture._add(conn, scratchpad, text, age=1)
                report = worker.run_consolidation()
                item = fixture._item(report, log_id)
                assert item["model_answer"] == LIBRARY
                if should_write:
                    assert item["decision"] == expected and item["target"] == LIBRARY
                    if mode == "apply":
                        assert [fact["id"] for fact in fixture._facts(living, LIBRARY)] == [log_id]
                        assert report["archived_logs"] == 1
                else:
                    _assert_no_write(conn, living, report, log_id, NO_EVIDENCE)
                    assert not os.path.exists(worker.archive_dir)


def test_r4_bounded_quotes_field_values_and_dates_pairs():
    bad = (
        "RiverLab 已完成验收。FileBox 相关附件已清理。",
        "RiverLab 已完成验收。FileBox 相关附件存放于 FileBox。",
        "RiverLab 已完成验收。引用：“上周，FileBox 已完成验收。”",
        "RiverLab 已完成验收。引用：“第一段。FileBox 已完成验收。”",
        "RiverLab 已完成验收。引用：“第一段。FileBox 已完成验收。",
        "RiverLab 已完成验收。引用：“第一段。2026-12-01 FileBox 已完成验收。”",
        "RiverLab 已完成验收。附件路径：2026-12-01 FileBox/hosts。",
        "2026-12-01 引用：“第一段。FileBox 已完成验收。”",
        "2026-12-01 附件路径：FileBox/hosts。",
        "2026-12-01 FileBox/hosts。",
        "引用：“FileBox”的缩略图生成已完成。",
        "引用：“FileBox：缩略图生成已完成。”",
        "附件路径：“FileBox。hosts”",
    )
    good = (
        "2026-12-01 FileBox 的缩略图生成已完成。",
        "【2026-12-01】FileBox 的缩略图生成已完成。",
        "FileBox 附件上传大小限制 20 MB。",
        "FileBox 的缩略图生成已完成。引用：“第一段。FileBox 已完成验收。”",
        "引用：“第一段。历史记录。”。FileBox 的缩略图生成已完成。",
        "“FileBox”的缩略图生成已完成。",
        "《FileBox》的缩略图生成已完成。",
        "FileBox 的“缩略图生成”已完成。",
        "2026-12-01 “FileBox”的缩略图生成已完成。",
        "[2026-12-01] FileBox：缩略图生成已完成。",
    )
    for text in bad:
        assert subject_name_evidence(text, NAMES) == [], repr(text)
    for text in good:
        assert subject_name_evidence(text, NAMES), repr(text)
    for mode in ("log", "apply"):
        for text, should_write in [(t, False) for t in bad] + [(t, True) for t in good]:
            llm = fixture._LLM(LIBRARY)
            with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
                log_id = fixture._add(conn, scratchpad, text, age=1)
                report = worker.run_consolidation()
                item = fixture._item(report, log_id)
                if should_write:
                    assert item["decision"] == ("would_route" if mode == "log" else "written"), (text, item)
                    assert item["target"] == LIBRARY
                    if mode == "apply":
                        assert [fact["id"] for fact in fixture._facts(living, LIBRARY)] == [log_id]
                        assert report["archived_logs"] == 1
                else:
                    _assert_no_write(conn, living, report, log_id, NO_EVIDENCE)
                    assert not os.path.exists(worker.archive_dir)


def test_r4_metadata_prefix_variants_keep_leading_subject_only():
    positives = (
        "2026-12-01 FileBox 的缩略图生成已完成。",
        "【2026-12-01】FileBox 的缩略图生成已完成。",
        "[2026-12-01] FileBox 的缩略图生成已完成。",
        "（2026-12-01）FileBox 的缩略图生成已完成。",
        "2026/12/01 FileBox 的缩略图生成已完成。",
        "2026-12-01 12:30:00 FileBox 的缩略图生成已完成。",
    )
    for text in positives:
        assert subject_name_evidence(text, NAMES), repr(text)
    assert subject_name_evidence("FileBox 2026-12-01 的缩略图生成已完成。", NAMES) == [(LIBRARY, 7)]
    for text in (
        "RiverLab 已完成验收。2026-12-01 FileBox/hosts。",
        "引用：“第一段。2026-12-01 FileBox 已完成验收。”",
        "附件路径：2026-12-01 FileBox/hosts。",
    ):
        assert subject_name_evidence(text, NAMES) == [], repr(text)


def test_r5_zero_raw_candidates_cannot_pass_by_stripping_date_prefix():
    glued = (
        ("2026-12-01FileBox 版本已经停用。", "2026-12-01FileBox 版本已经停用。"),
        ("2026-12-01T12:30:00FileBox 已停用。", "2026-12-01T12:30:00FileBox 已停用。"),
        ("2026-12-01 12:30:00FileBox 已停用。", "2026-12-01 12:30:00FileBox 已停用。"),
        ("2026/12/01FileBox 已停用。", "2026/12/01FileBox 已停用。"),
        ("2026.12.01FileBox 已停用。", "2026.12.01FileBox 已停用。"),
    )
    for _, text in glued:
        assert subject_name_evidence(text, NAMES) == [], text
    for mode in ("log", "apply"):
        for _, text in glued:
            llm = fixture._LLM(LIBRARY)
            with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
                log_id = fixture._add(conn, scratchpad, text, age=1)
                report = worker.run_consolidation()
                item = fixture._item(report, log_id)
                assert item["name_result"] == "no_match" and item["scores"] == []
                assert item["model_attempted"] is True and item["model_answer"] == LIBRARY
                _assert_no_write(conn, living, report, log_id, NO_EVIDENCE)
                now = fixture.NOW.strftime(TIME_FORMAT)
                assert _schedule(conn)[log_id] == (1, NO_EVIDENCE, now, now)
                assert not os.path.exists(worker.archive_dir)

    for llm, reason in ((fixture._LLM(""), "model_unknown"), (fixture._LLM(failure=True), "model_failed")):
        with fixture._env(llm, "apply") as (conn, scratchpad, living, worker):
            log_id = fixture._add(conn, scratchpad, "2026-12-01FileBox 版本已经停用。", age=1)
            report = worker.run_consolidation()
            _assert_no_write(conn, living, report, log_id, reason)
            assert fixture._item(report, log_id)["reason"] != NO_EVIDENCE


def test_r5_timestamp_case_bracket_and_spacing_pairs():
    positives = (
        "2026-12-01 FileBox 的缩略图生成已完成。",
        "2026-12-01T12:30:00 FileBox 的缩略图生成已完成。",
        "2026-12-01t12:30:00 FileBox 的缩略图生成已完成。",
        "2026-12-01 12:30:00 FileBox 的缩略图生成已完成。",
        "【2026-12-01】FileBox 的缩略图生成已完成。",
        "[2026-12-01T12:30:00] FileBox 的缩略图生成已完成。",
    )
    for text in positives:
        assert subject_name_evidence(text, NAMES), repr(text)
    for mode, expected in (("log", "would_route"), ("apply", "written")):
        for text in positives:
            llm = fixture._LLM(LIBRARY)
            with fixture._env(llm, mode) as (conn, scratchpad, living, worker):
                log_id = fixture._add(conn, scratchpad, text, age=1)
                report = worker.run_consolidation()
                item = fixture._item(report, log_id)
                assert item["decision"] == expected and item["target"] == LIBRARY, (text, item)
                assert item["scores"]
                if mode == "apply":
                    assert [fact["id"] for fact in fixture._facts(living, LIBRARY)] == [log_id]
                    assert report["archived_logs"] == 1
                else:
                    assert fixture._facts(living, LIBRARY) == []
                    assert report["archived_logs"] == 0


if __name__ == "__main__":
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_") and callable(value)]
    for test in tests:
        test()
    print(f"Issue #141 subject evidence: {len(tests)} tests passed")
