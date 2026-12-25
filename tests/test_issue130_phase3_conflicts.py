"""Issue #130 phase 3: same-attribute conflicts, supersedes evidence, undated/stale mutable state."""
import gzip
import json
import os

from baize.core.consolidator import DreamConsolidator
from baize.core.fact_conflicts import claims_conflict, extract_claims
from baize.core.living_state import LivingStateManager
from baize.storage.db import init_db
from tests import test_issue130_explicit_subject_routing as fixture

LIBRARY = fixture.LIBRARY
TIME_FORMAT = fixture.TIME_FORMAT
OLD_VALUE = "FileBox 的附件上传大小已限制为 20 MB。"
NEW_VALUE = "FileBox 的附件上传大小已限制为 50 MB。"
UNRELATED = "FileBox 的上传并发数为 4。"
MODEL_OLD = "FileBox 使用的模型为 deepseek-v3。"
MODEL_NEW = "FileBox 使用的模型改为 qwen-max。"
PORT_OLD = "FileBox 的端口配置为 8080。"
PORT_NEW = "FileBox 的端口配置改为 9090。"


def _facts(living, entity):
    return living.get_state(entity)["metadata"].get("facts", [])


def _history_facts(living, entity):
    rows = living.history(entity, limit=100)
    return [fact for row in rows for fact in row["metadata"].get("facts", []) if isinstance(fact, dict)]


def _archive_ids(path):
    with gzip.open(path, "rt", encoding="utf-8") as archive:
        return [json.loads(line)["id"] for line in archive]


def _supersede_column(conn, new_id, old_id):
    conn.execute("UPDATE scratchpad_log SET supersedes_id = ? WHERE id = ?", (old_id, new_id))
    conn.commit()


def test_same_attribute_conflict_is_deferred_until_explicit_supersedes_evidence():
    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, consolidator):
        old = fixture._add(conn, scratchpad, OLD_VALUE, age=2)
        first = consolidator.run_consolidation()
        assert fixture._item(first, old)["decision"] == "written"
        assert [fact["id"] for fact in _facts(living, LIBRARY)] == [old]
        old_archive = first["archive_file"]
        assert _archive_ids(old_archive) == [old]

        new = fixture._add(conn, scratchpad, NEW_VALUE, age=0)
        for _ in range(2):
            second = consolidator.run_consolidation()
            item = fixture._item(second, new)
            assert item["decision"] == "pending" and item["reason"] == "attribute_conflict"
            assert item["target"] == LIBRARY and item["via"] == "model"
            assert second["routing"]["summary"]["pending_reasons"] == {"attribute_conflict": 1}
            assert second["archived_logs"] == 0 and second["updated_states"] == []
            assert [fact["id"] for fact in _facts(living, LIBRARY)] == [old]
            assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (new,)).fetchone() == (new,)
            assert sorted(os.listdir(consolidator.archive_dir)) == [os.path.basename(old_archive)]
            assert _archive_ids(old_archive) == [old]
            metadata = living.get_state(LIBRARY)["metadata"]
            assert set(metadata) <= {"aliases", "facts"}
            assert "deferred" not in json.dumps(metadata, ensure_ascii=False)

        _supersede_column(conn, new, old)
        third = consolidator.run_consolidation()
        item = fixture._item(third, new)
        assert item["decision"] == "written" and item["target"] == LIBRARY and item["via"] == "model"
        assert third["archived_logs"] == 1 and _archive_ids(third["archive_file"]) == [new]
        assert os.path.exists(old_archive) and _archive_ids(old_archive) == [old]
        stored = _facts(living, LIBRARY)
        assert [fact["id"] for fact in stored] == [new]
        assert stored[0]["supersedes_id"] == old
        assert living.get_state(LIBRARY)["current_decision"] == "保持现有存储策略"
        history = _history_facts(living, LIBRARY)
        assert any(fact.get("id") == old and fact.get("text") == OLD_VALUE for fact in history)

        again = consolidator.run_consolidation()
        assert again["archived_logs"] == 0 and again["routing"]["items"] == []
        assert [fact["id"] for fact in _facts(living, LIBRARY)] == [new]
        assert len(_history_facts(living, LIBRARY)) == len(history)


def test_later_timestamp_without_supersession_does_not_win_and_unrelated_attributes_coexist():
    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, consolidator):
        old = fixture._add(conn, scratchpad, OLD_VALUE, age=3)
        assert consolidator.run_consolidation()["archived_logs"] == 1
        newer = fixture._add(conn, scratchpad, NEW_VALUE, age=0)
        report = consolidator.run_consolidation()
        item = fixture._item(report, newer)
        assert item["decision"] == "pending" and item["reason"] == "attribute_conflict"
        assert report["archived_logs"] == 0
        assert [fact["id"] for fact in _facts(living, LIBRARY)] == [old]

        unrelated = fixture._add(conn, scratchpad, UNRELATED, age=0)
        report = consolidator.run_consolidation()
        assert fixture._item(report, unrelated)["decision"] == "written"
        assert [fact["id"] for fact in _facts(living, LIBRARY)] == [old, unrelated]
        assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (newer,)).fetchone() == (newer,)


def test_same_run_conflicting_records_keep_earlier_and_defer_later():
    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, consolidator):
        old = fixture._add(conn, scratchpad, OLD_VALUE, age=3)
        new = fixture._add(conn, scratchpad, NEW_VALUE, age=0)
        report = consolidator.run_consolidation()
        assert fixture._item(report, old)["decision"] == "written"
        assert fixture._item(report, new)["decision"] == "pending"
        assert fixture._item(report, new)["reason"] == "attribute_conflict"
        assert [fact["id"] for fact in _facts(living, LIBRARY)] == [old]
        assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (new,)).fetchone() == (new,)
        assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (old,)).fetchone() is None


def test_model_and_port_conflicts_are_detected_with_different_value_spellings():
    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, consolidator):
        model_old = fixture._add(conn, scratchpad, MODEL_OLD, age=2)
        assert consolidator.run_consolidation()["archived_logs"] == 1
        model_new = fixture._add(conn, scratchpad, MODEL_NEW, age=0)
        report = consolidator.run_consolidation()
        assert fixture._item(report, model_new)["decision"] == "pending"
        assert fixture._item(report, model_new)["reason"] == "attribute_conflict"

        port_old = fixture._add(conn, scratchpad, PORT_OLD, age=2)
        assert consolidator.run_consolidation()["archived_logs"] == 1
        port_new = fixture._add(conn, scratchpad, PORT_NEW, age=0)
        report = consolidator.run_consolidation()
        assert fixture._item(report, port_new)["decision"] == "pending"
        assert fixture._item(report, port_new)["reason"] == "attribute_conflict"
        assert [fact["id"] for fact in _facts(living, LIBRARY)] == [model_old, port_old]
        assert fixture._item(report, model_new)["reason"] == "attribute_conflict"


def test_conflict_defers_in_log_mode_and_dry_run_does_not_write_or_archive():
    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, consolidator):
        old = fixture._add(conn, scratchpad, OLD_VALUE, age=2)
        consolidator.run_consolidation()
        new = fixture._add(conn, scratchpad, NEW_VALUE, age=0)
        before = [living.get_state(entity) for entity in (LIBRARY, fixture.DEVICE, fixture.OTHER)]
        archives = sorted(os.listdir(consolidator.archive_dir))
        preview = consolidator.run_consolidation(dry_run=True)
        assert fixture._item(preview, new)["decision"] == "pending"
        assert fixture._item(preview, new)["reason"] == "attribute_conflict"
        assert [living.get_state(entity) for entity in (LIBRARY, fixture.DEVICE, fixture.OTHER)] == before
        assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (new,)).fetchone() == (new,)
        assert sorted(os.listdir(consolidator.archive_dir)) == archives

    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "log") as (conn, scratchpad, living, consolidator):
        old = 9001
        living.update_decision(
            LIBRARY, "资料存储", "保持现有存储策略",
            metadata={"aliases": ["FileBox"], "facts": [{"id": old, "text": OLD_VALUE,
                                                          "created_at": "2026-12-18 12:00:00"}]},
        )
        new = fixture._add(conn, scratchpad, NEW_VALUE, age=0)
        report = consolidator.run_consolidation()
        item = fixture._item(report, new)
        assert item["decision"] == "pending" and item["reason"] == "attribute_conflict"
        assert report["routing"]["mode"] == "log" and report["archived_logs"] == 0
        assert [fact["id"] for fact in _facts(living, LIBRARY)] == [old]
        assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (new,)).fetchone() == (new,)
        assert not os.path.exists(consolidator.archive_dir)


def test_pending_superseded_old_record_stays_hot_and_only_new_becomes_current():
    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, consolidator):
        old = fixture._add(conn, scratchpad, OLD_VALUE, age=2)
        new = fixture._add(conn, scratchpad, NEW_VALUE, age=0)
        from baize.core.supersession import supersede

        supersede(conn, "scratchpad_log", new, old)
        report = consolidator.run_consolidation()
        assert fixture._item(report, old)["decision"] == "superseded"
        assert fixture._item(report, new)["decision"] == "written"
        assert report["archived_logs"] == 1
        assert [fact["id"] for fact in _facts(living, LIBRARY)] == [new]
        assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (old,)).fetchone() == (old,)
        assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (new,)).fetchone() is None


def test_missing_invalid_and_age_boundaries_for_mutable_state():
    for stamp, reason in ((None, "invalid_created_at"), ("", "invalid_created_at"),
                          ("not-a-timestamp", "invalid_created_at")):
        llm = fixture._LLM(LIBRARY)
        with fixture._env(llm, "apply") as (conn, scratchpad, living, consolidator):
            log_id = fixture._add(conn, scratchpad, NEW_VALUE, created_at=stamp)
            for _ in range(2):
                report = consolidator.run_consolidation()
                item = fixture._item(report, log_id)
                assert item["decision"] == "pending" and item["reason"] == reason
                assert item["target"] is None and item["via"] is None
                assert llm.calls == [] and report["archived_logs"] == 0
                assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (log_id,)).fetchone() == (log_id,)
                assert _facts(living, LIBRARY) == []

    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, consolidator):
        edge = fixture._add(conn, scratchpad, NEW_VALUE, age=14)
        report = consolidator.run_consolidation()
        assert fixture._item(report, edge)["decision"] == "written"
        assert fixture._item(report, edge)["age_days"] == 14
        assert [fact["id"] for fact in _facts(living, LIBRARY)] == [edge]

    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, consolidator):
        stale = fixture._add(conn, scratchpad, NEW_VALUE, age=15)
        for _ in range(2):
            report = consolidator.run_consolidation()
            item = fixture._item(report, stale)
            assert item["decision"] == "pending" and item["reason"] == "stale"
            assert item["stale"] is True
            assert llm.calls == [] and report["archived_logs"] == 0
            assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (stale,)).fetchone() == (stale,)
            assert _facts(living, LIBRARY) == []


def test_legal_anchor_and_old_immutable_fact_keep_existing_behavior():
    with fixture._env(None, "apply") as (conn, scratchpad, living, consolidator):
        log_id = fixture._add(
            conn, scratchpad, "proj:library 于 2019 年完成首次部署。", created_at="2020-01-01 00:00:00",
        )
        report = consolidator.run_consolidation()
        item = fixture._item(report, log_id)
        assert item["via"] == "anchor" and item["decision"] == "written"
        assert [fact["id"] for fact in _facts(living, LIBRARY)] == [log_id]


def test_incidental_attachment_path_or_tool_mention_never_becomes_current_state():
    for suffix in ("附件路径 FileBox/hosts。", "工具清单仅列出 FileBox 供归档。"):
        for age in (0, 14):
            llm = fixture._LLM("")
            with fixture._env(llm, "apply") as (conn, scratchpad, living, consolidator):
                text = "另一台设备的验收已完成。" + suffix
                log_id = fixture._add(conn, scratchpad, text, age=age)
                report = consolidator.run_consolidation()
                item = fixture._item(report, log_id)
                assert item["decision"] == "pending" and item["reason"] == "model_unknown"
                assert item["target"] is None and item["via"] is None
                assert report["archived_logs"] == 0
                assert _facts(living, LIBRARY) == [] and _facts(living, fixture.DEVICE) == []
                assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (log_id,)).fetchone() == (log_id,)


def test_fresh_explicit_fact_still_becomes_current_state():
    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, consolidator):
        log_id = fixture._add(conn, scratchpad, fixture.SUBJECT, age=0)
        report = consolidator.run_consolidation()
        item = fixture._item(report, log_id)
        assert item["decision"] == "written" and item["target"] == LIBRARY and item["via"] == "model"
        assert [fact["id"] for fact in _facts(living, LIBRARY)] == [log_id]
        assert len(llm.calls) == 1


class _CandidateLLM:
    def __init__(self, entity=LIBRARY):
        self.entity = entity
        self.calls = []

    def chat(self, system, user):
        self.calls.append((system, user))
        return json.dumps({"is_fact": True, "entity": self.entity}, ensure_ascii=False)


def test_candidate_mutable_state_uses_same_time_and_conflict_guard():
    llm = _CandidateLLM()
    with fixture._env(llm, "apply") as (conn, scratchpad, living, consolidator):
        good = scratchpad.append_log("s", "user", PORT_OLD, source_scope="dm")
        scratchpad.mark_judged(good, "candidate", 0.9, "batch_judge", None)
        stale = scratchpad.append_log("s", "user", "FileBox 的端口配置改为 7070。", source_scope="dm")
        scratchpad.mark_judged(stale, "candidate", 0.9, "batch_judge", None)
        conn.execute("UPDATE scratchpad_log SET created_at = ? WHERE id = ?",
                     ((fixture.NOW - fixture.timedelta(days=15)).strftime(TIME_FORMAT), stale))
        fresh_conflict = scratchpad.append_log("s", "user", PORT_NEW, source_scope="dm")
        scratchpad.mark_judged(fresh_conflict, "candidate", 0.9, "batch_judge", None)
        conn.commit()
        report = consolidator.run_consolidation()
        assert [fact["id"] for fact in _facts(living, LIBRARY)] == [good]
        assert fixture._item(report, fresh_conflict)["decision"] == "pending"
        assert fixture._item(report, fresh_conflict)["reason"] == "attribute_conflict"
        assert fixture._item(report, stale)["decision"] == "pending"
        assert fixture._item(report, stale)["reason"] == "stale"


def test_natural_language_state_conflicts_are_parsed():
    pairs = [
        ("FileBox 使用 DeepSeek-V4.1-Flash。", "FileBox 使用 Qwen3.8-27B。"),
        ("服务器运行在 192.0.2.1。", "服务器运行在 192.0.2.2。"),
        ("附件上传大小限制 20 MB。", "附件上传大小限制 50 MB。"),
    ]
    for old_text, new_text in pairs:
        for names in ((), ("FileBox",)):
            old_claims = extract_claims(old_text, names)
            new_claims = extract_claims(new_text, names)
            assert old_claims and new_claims, (old_text, new_text, names)
            assert claims_conflict(old_claims, new_claims), (old_text, new_text, names, old_claims, new_claims)


def test_natural_language_state_conflicts_are_deferred_in_consolidation():
    pairs = [
        ("FileBox 使用 DeepSeek-V4.1-Flash。", "FileBox 使用 Qwen3.8-27B。"),
        ("FileBox 服务器运行在 192.0.2.1。", "FileBox 服务器运行在 192.0.2.2。"),
        ("FileBox 附件上传大小限制 20 MB。", "FileBox 附件上传大小限制 50 MB。"),
        ("FileBox 的附件上传大小限制 20 MB。", "FileBox 的附件上传大小限制 50 MB。"),
    ]
    for old_text, new_text in pairs:
        llm = fixture._LLM(LIBRARY)
        with fixture._env(llm, "apply") as (conn, scratchpad, living, consolidator):
            old = fixture._add(conn, scratchpad, old_text, age=2)
            first = consolidator.run_consolidation()
            assert fixture._item(first, old)["decision"] == "written"
            assert [fact["id"] for fact in _facts(living, LIBRARY)] == [old]
            new = fixture._add(conn, scratchpad, new_text, age=0)
            report = consolidator.run_consolidation()
            item = fixture._item(report, new)
            assert item["decision"] == "pending" and item["reason"] == "attribute_conflict", (old_text, new_text, item)
            assert item["target"] == LIBRARY
            assert [fact["id"] for fact in _facts(living, LIBRARY)] == [old]
            assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (new,)).fetchone() == (new,)
            assert report["archived_logs"] == 0


def test_same_sentence_different_attributes_are_not_falsely_blocked():
    left = extract_claims("FileBox 使用 DeepSeek-V4.1-Flash，端口配置为 8080。", ("FileBox",))
    right = extract_claims("FileBox 使用 DeepSeek-V4.1-Flash，附件上传大小限制 20 MB。", ("FileBox",))
    assert len(left) >= 2 and len(right) >= 2, (left, right)
    assert not claims_conflict(left, right), (left, right)

    multi_old = extract_claims("FileBox 使用 DeepSeek-V4.1-Flash，附件上传大小限制 20 MB。", ("FileBox",))
    multi_new = extract_claims("FileBox 使用 Qwen3.8-27B，附件上传大小限制 20 MB。", ("FileBox",))
    assert claims_conflict(multi_old, multi_new)

    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, consolidator):
        first = fixture._add(conn, scratchpad, "FileBox 使用 DeepSeek-V4.1-Flash，端口配置为 8080。", age=2)
        assert consolidator.run_consolidation()["archived_logs"] == 1
        second = fixture._add(conn, scratchpad, "FileBox 使用 DeepSeek-V4.1-Flash，附件上传大小限制 20 MB。", age=0)
        report = consolidator.run_consolidation()
        assert fixture._item(report, second)["decision"] == "written"
        assert [fact["id"] for fact in _facts(living, LIBRARY)] == [first, second]


def test_unparsable_mutable_state_is_conservatively_deferred():
    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, consolidator):
        old = fixture._add(conn, scratchpad, "FileBox 使用 DeepSeek-V4.1-Flash。", age=2)
        assert consolidator.run_consolidation()["archived_logs"] == 1
        unparsed = fixture._add(conn, scratchpad, "FileBox 当前状态有变化。", age=0)
        report = consolidator.run_consolidation()
        item = fixture._item(report, unparsed)
        assert item["decision"] == "pending" and item["reason"] == "attribute_unparsed", item
        assert [fact["id"] for fact in _facts(living, LIBRARY)] == [old]
        assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (unparsed,)).fetchone() == (unparsed,)
        assert report["archived_logs"] == 0
        assert report["routing"]["summary"]["pending_reasons"] == {"attribute_unparsed": 1}

    llm = fixture._LLM(LIBRARY)
    with fixture._env(llm, "apply") as (conn, scratchpad, living, consolidator):
        living.update_decision(
            LIBRARY, "资料存储", "保持现有存储策略",
            metadata={"aliases": ["FileBox"], "facts": [{"id": 9001, "text": "FileBox 当前状态有变化。",
                                                          "created_at": "2026-12-18 12:00:00"}]},
        )
        fresh = fixture._add(conn, scratchpad, "FileBox 使用 Qwen3.8-27B。", age=0)
        report = consolidator.run_consolidation()
        item = fixture._item(report, fresh)
        assert item["decision"] == "pending" and item["reason"] == "attribute_unparsed", item
        assert [fact["id"] for fact in _facts(living, LIBRARY)] == [9001]
        assert conn.execute("SELECT id FROM scratchpad_log WHERE id = ?", (fresh,)).fetchone() == (fresh,)
        assert report["archived_logs"] == 0


if __name__ == "__main__":
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_") and callable(value)]
    for test in tests:
        test()
    print(f"Issue #130 phase 3 conflicts: {len(tests)} tests passed")
