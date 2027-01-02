"""Issue #130 phase 1: unanchored explicit facts need System 2 subject confirmation."""
import contextlib
import gzip
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from unittest import mock

from baize.core import consolidator as consolidator_module
from baize.core.consolidator import DreamConsolidator
from baize.core.fact_router import pick_winner, rank_entities
from baize.core.living_state import LivingStateManager
from baize.core.normalization import idempotency_key
from baize.core.scratchpad import ScratchpadManager
from baize.storage.db import init_db

LIBRARY = "proj:library"
DEVICE = "proj:device"
OTHER = "proj:other"
NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
ENV_NAMES = (
    "CORTEX_FACT_ROUTING", "CORTEX_BATCH_JUDGE", "CORTEX_LLM_URL", "CORTEX_LLM_KEY",
    "CORTEX_REASONING_MODEL", "CORTEX_MEMORY_MIGRATION", "CORTEX_UNANCHORED_EXPLICIT",
)
SUBJECT = "FileBox 的附件上传大小已限制为 20 MB。"
INCIDENTAL = "家用主机验收完成,双网卡已验证。附件存放于 FileBox。"
IMPLICIT = "这台双网口主机的验收已完成。"


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz is not None else NOW.replace(tzinfo=None)


class _LLM:
    def __init__(self, entity=LIBRARY, failure=False):
        self.answer = json.dumps({"entity": entity}, ensure_ascii=False)
        self.failure = failure
        self.calls = []

    def chat(self, system, user):
        self.calls.append((system, user))
        if self.failure:
            raise RuntimeError("synthetic model failure")
        return self.answer


@contextlib.contextmanager
def _env(llm=None, mode="apply"):
    with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.dict(os.environ))
        for name in ENV_NAMES:
            os.environ.pop(name, None)
        os.environ["CORTEX_FACT_ROUTING"] = mode
        stack.enter_context(mock.patch.object(consolidator_module, "datetime", _Clock))
        conn = init_db(os.path.join(directory, "test.db"))
        stack.callback(conn.close)
        living = LivingStateManager(conn)
        living.update_decision(LIBRARY, "资料存储", "保持现有存储策略", metadata={"aliases": ["FileBox"]})
        living.update_decision(DEVICE, "家用主机", "保持双网口配置")
        living.update_decision(OTHER, "备用工具", "保持现状")
        consolidator = DreamConsolidator(conn, archive_dir=os.path.join(directory, "archive"), llm_client=llm)
        yield conn, ScratchpadManager(conn), living, consolidator


def _add(conn, scratchpad, text, *, age=0, created_at="valid", scope="dm"):
    log_id = scratchpad.add_explicit(
        "test", text, "fact", "synthetic", idempotency_key("test", text), "default", source_scope=scope,
    )
    stamp = (NOW - timedelta(days=age)).strftime(TIME_FORMAT) if created_at == "valid" else created_at
    conn.execute("UPDATE scratchpad_log SET created_at = ? WHERE id = ?", (stamp, log_id))
    conn.commit()
    return log_id


def _item(report, log_id):
    return next(item for item in report["routing"]["items"] if item["id"] == log_id)


def _facts(living, entity):
    return living.get_state(entity)["metadata"].get("facts", [])


def _assert_pending(conn, living, report, log_id, reason):
    item = _item(report, log_id)
    assert item["decision"] == "pending" and item["reason"] == reason, item
    assert item["target"] is None and item["via"] is None
    assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (log_id,)).fetchone() == (log_id,)
    assert all(_facts(living, entity) == [] for entity in (LIBRARY, DEVICE, OTHER))
    assert report["archived_logs"] == 0 and report["archive_file"] is None


def test_name_candidates_never_bypass_missing_failed_or_unknown_system2():
    for mode in ("log", "apply"):
        for text in (SUBJECT, INCIDENTAL):
            for label in ("missing", "failed", "unknown", "undecidable"):
                llm = None if label == "missing" else _LLM(
                    entity="proj:missing" if label == "unknown" else "", failure=label == "failed",
                )
                reason = {"missing": "no_system2", "failed": "model_failed"}.get(label, "model_unknown")
                with _env(llm, mode) as (conn, scratchpad, living, consolidator):
                    log_id = _add(conn, scratchpad, text)
                    report = consolidator.run_consolidation()
                    _assert_pending(conn, living, report, log_id, reason)
                    assert _item(report, log_id)["scores"][0] == [LIBRARY, 7]


def test_env_clears_and_restores_unanchored_explicit_policy():
    policy = "CORTEX_UNANCHORED_EXPLICIT"
    with mock.patch.dict(os.environ, {policy: "defer"}):
        with _env():
            assert os.environ.get(policy) is None
        assert os.environ[policy] == "defer"


def test_explicit_subject_is_model_confirmed_and_is_idempotent():
    for age in (0, 14):
        llm = _LLM()
        with _env(llm) as (conn, scratchpad, living, consolidator):
            log_id = _add(conn, scratchpad, SUBJECT, age=age)
            report = consolidator.run_consolidation()
            item = _item(report, log_id)
            assert item["via"] == "model" and item["target"] == LIBRARY and item["decision"] == "written"
            assert item["age_days"] == age and item["name_result"] == "candidate"
            assert report["archived_logs"] == 1 and len(llm.calls) == 1
            assert [fact["id"] for fact in _facts(living, LIBRARY)] == [log_id]
            with gzip.open(report["archive_file"], "rt", encoding="utf-8") as archive:
                assert [json.loads(line)["id"] for line in archive] == [log_id]
            again = consolidator.run_consolidation()
            assert again["archived_logs"] == 0 and again["routing"]["items"] == []
            assert len(_facts(living, LIBRARY)) == 1 and len(llm.calls) == 1
            assert living.get_state(LIBRARY)["current_decision"] == "保持现有存储策略"


def test_candidate_mismatch_never_chooses_the_second_or_another_card():
    text = "家用主机验收完成。备份路径 FileBox/hosts;附件存放于 FileBox。"
    for target in (DEVICE, OTHER):
        llm = _LLM(target)
        with _env(llm) as (conn, scratchpad, living, consolidator):
            snap = consolidator._take_snapshot(None)
            ranked = rank_entities(text, snap.names_by_entity)
            assert pick_winner(ranked) == LIBRARY and ranked[1][0] == DEVICE
            log_id = _add(conn, scratchpad, text)
            report = consolidator.run_consolidation()
            _assert_pending(conn, living, report, log_id, "model_candidate_mismatch")
            assert len(llm.calls) == 1 and _item(report, log_id)["model_answer"] == target


def test_model_cannot_choose_an_unmentioned_card_when_name_candidates_are_ambiguous():
    text = "FileBox 与家用主机都已完成联调。"
    llm = _LLM(OTHER)
    with _env(llm) as (conn, scratchpad, living, consolidator):
        snap = consolidator._take_snapshot(None)
        assert pick_winner(rank_entities(text, snap.names_by_entity)) is None
        log_id = _add(conn, scratchpad, text)
        report = consolidator.run_consolidation()
        _assert_pending(conn, living, report, log_id, "model_candidate_mismatch")


def test_only_incidental_mentions_remain_pending_when_subject_has_no_card():
    for age in (0, 14):
        for suffix in ("附件存放于 FileBox。", "备份路径为 FileBox/hosts。", "依赖清单包含 FileBox。"):
            llm = _LLM("")
            with _env(llm) as (conn, scratchpad, living, consolidator):
                text = "另一台设备的验收已完成。" + suffix
                log_id = _add(conn, scratchpad, text, age=age)
                report = consolidator.run_consolidation()
                _assert_pending(conn, living, report, log_id, "model_unknown")
                assert len(llm.calls) == 1
                system, user = llm.calls[0]
                assert "附件、备份路径、依赖清单" in system
                assert text in user


def test_no_name_candidate_never_writes_from_model_choice_alone():
    for age in (0, 14):
        for target in (DEVICE, ""):
            llm = _LLM(target)
            with _env(llm) as (conn, scratchpad, living, consolidator):
                log_id = _add(conn, scratchpad, IMPLICIT, age=age)
                report = consolidator.run_consolidation()
                item = _item(report, log_id)
                assert item["scores"] == [] and item["name_result"] == "no_match"
                if target:
                    _assert_pending(conn, living, report, log_id, "model_no_subject_evidence")
                    assert item["model_answer"] == DEVICE and len(llm.calls) == 1
                else:
                    _assert_pending(conn, living, report, log_id, "model_unknown")


def test_model_answer_without_entity_stays_pending():
    llm = _LLM("")
    llm.answer = json.dumps({"card": LIBRARY})
    with _env(llm) as (conn, scratchpad, living, consolidator):
        log_id = _add(conn, scratchpad, SUBJECT)
        report = consolidator.run_consolidation()
        _assert_pending(conn, living, report, log_id, "model_unknown")


def test_fifteen_days_and_all_invalid_timestamps_stay_hot_without_model_calls():
    for text in (SUBJECT, INCIDENTAL, IMPLICIT):
        for stamp in ("fifteen_days", None, "", "not-a-timestamp"):
            llm = _LLM()
            with _env(llm) as (conn, scratchpad, living, consolidator):
                log_id = _add(conn, scratchpad, text, age=15) if stamp == "fifteen_days" else _add(
                    conn, scratchpad, text, created_at=stamp,
                )
                before = conn.execute("SELECT * FROM scratchpad_log WHERE id = ?", (log_id,)).fetchone()
                reason = "stale" if stamp == "fifteen_days" else "invalid_created_at"
                for report in (consolidator.run_consolidation(), consolidator.run_consolidation()):
                    _assert_pending(conn, living, report, log_id, reason)
                    assert conn.execute("SELECT * FROM scratchpad_log WHERE id = ?", (log_id,)).fetchone() == before
                    assert llm.calls == []
                    item = _item(report, log_id)
                    assert item["age_days"] == (15 if stamp == "fifteen_days" else None)


def test_legal_anchor_bypasses_model_and_age_but_unknown_or_ambiguous_never_guess():
    for stamp in (None, "", "bad", "2020-01-01 00:00:00"):
        llm = _LLM(failure=True)
        with _env(llm) as (conn, scratchpad, living, consolidator):
            living.update_decision(DEVICE, "家用主机", "保持双网口配置", metadata={"aliases": ["shared"]})
            living.update_decision(OTHER, "备用工具", "保持现状", metadata={"aliases": ["shared"]})
            known = _add(conn, scratchpad, "proj:library 上传大小为 20 MB。", created_at=stamp)
            unknown = _add(conn, scratchpad, "proj:missing FileBox 上传大小为 20 MB。", created_at=stamp)
            ambiguous = _add(conn, scratchpad, "proj:shared FileBox 上传大小为 20 MB。", created_at=stamp)
            report = consolidator.run_consolidation()
            assert _item(report, known)["via"] == "anchor" and _item(report, known)["decision"] == "written"
            assert _item(report, unknown)["reason"] == "anchor_unknown"
            assert _item(report, ambiguous)["reason"] == "anchor_ambiguous"
            assert [fact["id"] for fact in _facts(living, LIBRARY)] == [known]
            assert [row[0] for row in conn.execute("SELECT id FROM scratchpad_log ORDER BY id")] == [unknown, ambiguous]
            assert llm.calls == []


def test_missing_timestamp_and_fresh_fact_can_be_processed_in_the_same_run():
    llm = _LLM()
    with _env(llm) as (conn, scratchpad, living, consolidator):
        invalid = _add(conn, scratchpad, "FileBox 的历史上传限制。", created_at=None)
        fresh = _add(conn, scratchpad, SUBJECT)
        report = consolidator.run_consolidation()
        assert _item(report, invalid)["decision"] == "pending"
        assert _item(report, invalid)["reason"] == "invalid_created_at"
        assert _item(report, fresh)["decision"] == "written" and _item(report, fresh)["via"] == "model"
        assert [fact["id"] for fact in _facts(living, LIBRARY)] == [fresh]
        assert [row[0] for row in conn.execute("SELECT id FROM scratchpad_log")] == [invalid]
        assert len(llm.calls) == 1


def test_age_days_rejects_non_strings_empty_and_malformed_timestamps():
    stamps = (
        None, "", "not-a-timestamp", 1797912345, 0, 1797912345.5, True, False,
        b"2026-12-20 12:00:00", bytearray(b"2026-12-20 12:00:00"),
        memoryview(b"2026-12-20 12:00:00"), [], {}, (), object(),
    )
    with mock.patch.object(consolidator_module, "datetime", _Clock):
        for stamp in stamps:
            assert consolidator_module._age_days(stamp) is None, stamp
        assert consolidator_module._age_days("2026-12-20 12:00:00") == 0
        assert consolidator_module._age_days("2026-12-06 12:00:00") == 14


def test_invalid_timestamp_types_stay_pending_without_model_writes_or_archive():
    stamps = (1797912345, 1797912345.5, 0, True, b"2026-12-20 12:00:00", None, "", "not-a-timestamp")
    for stamp in stamps:
        llm = _LLM()
        with _env(llm) as (conn, scratchpad, living, consolidator):
            log_id = _add(conn, scratchpad, SUBJECT, created_at=stamp)
            before = conn.execute("SELECT * FROM scratchpad_log WHERE id = ?", (log_id,)).fetchone()
            states_before = [living.get_state(entity) for entity in (LIBRARY, DEVICE, OTHER)]
            for attempt in range(2):
                report = consolidator.run_consolidation()
                _assert_pending(conn, living, report, log_id, "invalid_created_at")
                assert _item(report, log_id)["age_days"] is None
                assert report["routing"]["summary"]["model_calls"] == 0 and llm.calls == []
                assert conn.execute("SELECT * FROM scratchpad_log WHERE id = ?", (log_id,)).fetchone() == before
                assert [living.get_state(entity) for entity in (LIBRARY, DEVICE, OTHER)] == states_before
                assert not os.path.exists(consolidator.archive_dir)


def test_mixed_timestamp_types_preserve_invalid_rows_and_process_only_valid_facts():
    llm = _LLM()
    with _env(llm) as (conn, scratchpad, living, consolidator):
        first = _add(conn, scratchpad, SUBJECT)
        stamps = (1797912345, 1797912345.5, 0, True, b"2026-12-20 12:00:00", None, "", "not-a-timestamp")
        invalid = [
            _add(conn, scratchpad, f"FileBox 的历史上传限制 {position}。", created_at=stamp)
            for position, stamp in enumerate(stamps)
        ]
        last = _add(conn, scratchpad, "FileBox 的上传并发数为 4。")
        before = [conn.execute("SELECT * FROM scratchpad_log WHERE id = ?", (log_id,)).fetchone() for log_id in invalid]
        report = consolidator.run_consolidation()
        for log_id in invalid:
            item = _item(report, log_id)
            assert item["decision"] == "pending" and item["reason"] == "invalid_created_at"
            assert item["target"] is None and item["via"] is None and item["age_days"] is None
        for log_id in (first, last):
            item = _item(report, log_id)
            assert item["decision"] == "written" and item["via"] == "model" and item["target"] == LIBRARY
        assert conn.execute("SELECT * FROM scratchpad_log ORDER BY id").fetchall() == before
        assert [fact["id"] for fact in _facts(living, LIBRARY)] == [first, last]
        assert _facts(living, DEVICE) == [] and _facts(living, OTHER) == []
        assert report["archived_logs"] == 2 and report["routing"]["summary"]["model_calls"] == 2
        assert len(llm.calls) == 2 and all("历史上传限制" not in user for system, user in llm.calls)
        with gzip.open(report["archive_file"], "rt", encoding="utf-8") as archive:
            assert [json.loads(line)["id"] for line in archive] == [first, last]
        again = consolidator.run_consolidation()
        assert again["archived_logs"] == 0 and again["archive_file"] is None
        assert conn.execute("SELECT * FROM scratchpad_log ORDER BY id").fetchall() == before
        assert [fact["id"] for fact in _facts(living, LIBRARY)] == [first, last] and len(llm.calls) == 2


def test_group_and_unknown_scopes_never_reach_model_or_card_even_with_anchor():
    for scope in ("group", None):
        for text in (SUBJECT, "proj:library 上传大小为 20 MB。"):
            llm = _LLM()
            with _env(llm) as (conn, scratchpad, living, consolidator):
                log_id = _add(conn, scratchpad, text, scope=scope)
                report = consolidator.run_consolidation()
                reason = "source_scope_group" if scope else "source_scope_unknown"
                _assert_pending(conn, living, report, log_id, reason)
                assert llm.calls == []


if __name__ == "__main__":
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_") and callable(value)]
    for test in tests:
        test()
    print(f"Issue #130 explicit subject routing: {len(tests)} tests passed")
