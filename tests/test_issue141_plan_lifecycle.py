"""Issue #141 第二项：同一任务已有完成记录时，旧计划留在草稿。"""
import os

import pytest

from tests.test_issue130_explicit_subject_routing import (
    DEVICE, LIBRARY, _LLM, _add, _env, _facts, _item,
)

PLAN = "FileBox 计划下周完成缩略图生成。"
DONE = "FileBox 的缩略图生成已完成。"
REASON = "plan_completed_later"


def _assert_held(conn, report, plan_id):
    item = _item(report, plan_id)
    assert (item["decision"], item["reason"], item["target"], item["via"]) == (
        "pending", REASON, LIBRARY, "model",
    )
    assert report["routing"]["summary"]["pending_reasons"][REASON] == 1
    skipped = [row for row in report["skipped_explicit"] if row["id"] == plan_id]
    assert len(skipped) == 1 and skipped[0]["kind"] == "deferred"
    assert "这条计划已有更晚的完成记录" in skipped[0]["reason"]
    assert conn.execute(
        "SELECT supersedes_id, expired_at FROM scratchpad_log WHERE id = ?", (plan_id,)
    ).fetchone() == (None, None)
    assert conn.execute(
        "SELECT log_id FROM archived_fact_sources WHERE log_id = ?", (plan_id,)
    ).fetchone() is None


def test_later_completion_already_on_card_keeps_plan_in_scratchpad():
    llm = _LLM()
    with _env(llm) as (conn, scratchpad, living, worker):
        done = _add(conn, scratchpad, DONE, age=1)
        assert _item(worker.run_consolidation(), done)["decision"] == "written"
        before = living.get_state(LIBRARY)
        assert [f["id"] for f in before["metadata"]["facts"]] == [done]
        edges = list(conn.execute("SELECT * FROM graph_edges"))
        plan = _add(conn, scratchpad, PLAN, age=14)
        report = worker.run_consolidation()
        _assert_held(conn, report, plan)
        assert report["archived_logs"] == 0 and report["updated_states"] == []
        assert living.get_state(LIBRARY) == before
        assert list(conn.execute("SELECT * FROM graph_edges")) == edges
        assert conn.execute(
            "SELECT last_outcome FROM scratchpad_routing WHERE log_id = ?", (plan,)
        ).fetchone() == (REASON,)
        assert len(llm.calls) == 2


@pytest.mark.parametrize("plan_text, done_text", [
    (PLAN, DONE),
    ("FileBox 打算周五做验收。", "FileBox 已完成验收。"),
    ("FileBox 准备把图片预览上线。", "FileBox 的图片预览已上线。"),
    ("FileBox 待办：导出报表。", "FileBox 导出报表做完了。"),
    ("FileBox 下一步要修复上传错误。", "FileBox 上传错误已修复。"),
    ("FileBox 的索引重建还没做。", "资料存储的索引重建搞定了。"),
    ("FileBox 计划周五搞定图片迁移。", "FileBox 图片迁移已完成。"),
    ("FileBox 计划在周五之前完成验收。", "FileBox 已完成验收。"),
    ("FileBox 计划下周五验收。", "proj:library 昨天已完成验收。"),
])
def test_same_batch_completion_preserves_other_facts_in_source_order(plan_text, done_text):
    llm = _LLM()
    with _env(llm) as (conn, scratchpad, living, worker):
        done = _add(conn, scratchpad, done_text)
        plan = _add(conn, scratchpad, plan_text, age=2)
        other = _add(conn, scratchpad, "FileBox 的文档共三卷。", age=1)
        report = worker.run_consolidation()
        _assert_held(conn, report, plan)
        assert [item["id"] for item in report["routing"]["items"]] == [plan, other, done]
        assert _item(report, done)["decision"] == "written"
        facts = _facts(living, LIBRARY)
        assert [fact["id"] for fact in facts] == [other, done]
        assert all("supersedes_id" not in fact for fact in facts)
        assert living.get_state(LIBRARY)["current_decision"] == "保持现有存储策略"
        assert report["archived_logs"] == 2
        assert len(llm.calls) == (2 if done_text.startswith("proj:") else 3)


def test_same_second_uses_id_only_within_batch_and_log_still_reports_reason():
    with _env(_LLM(), "log") as (conn, scratchpad, living, worker):
        plan = _add(conn, scratchpad, PLAN)
        done = _add(conn, scratchpad, DONE)
        preview = worker.run_consolidation(dry_run=True)
        _assert_held(conn, preview, plan)
        assert conn.execute("SELECT count(*) FROM scratchpad_routing").fetchone() == (0,)
        report = worker.run_consolidation()
        _assert_held(conn, report, plan)
        assert _item(report, done)["decision"] == "would_route"
        assert report["archived_logs"] == 0 and not _facts(living, LIBRARY)


@pytest.mark.parametrize("stamp", ["2026-12-20 12:00:00", "2026-12-19 12:00:00", None, "unknown"])
def test_card_evidence_requires_strictly_later_timestamp_even_with_higher_id(stamp):
    with _env(_LLM()) as (conn, scratchpad, living, worker):
        plan = _add(conn, scratchpad, PLAN)
        existing = {"id": plan + 10, "text": DONE, "created_at": stamp}
        living.update_decision(LIBRARY, "资料存储", "保持现有存储策略", metadata={"facts": [existing]})
        assert _item(worker.run_consolidation(), plan)["decision"] == "written"
        assert _facts(living, LIBRARY)[0] == existing


@pytest.mark.parametrize("plan_text, later_text", [
    (PLAN, None),
    (PLAN, "FileBox 的缩略图生成正在测试。"),
    (PLAN, "FileBox 的缩略图生成还没搞定。"),
    (PLAN, "FileBox 的缩略图生成未能搞定。"),
    (PLAN, "FileBox 的缩略图生成明天搞定。"),
    (PLAN, "FileBox 的缩略图生成已完成一半。"),
    (PLAN, "FileBox 的缩略图生成已完成吗？"),
    (PLAN, "FileBox 计划明天搞定缩略图生成。"),
    (PLAN, "FileBox 的缩略图下载已完成。"),
    (PLAN, "FileBox 的缩略图生成还在排队，文档导出已完成。"),
    (PLAN, "proj:library RiverLab 的缩略图生成已完成。"),
    ("FileBox 之前计划过缩略图生成（已做完）。", DONE),
    ("FileBox 之前计划下周完成缩略图生成。", DONE),
    ("FileBox 原计划下周完成缩略图生成。", DONE),
    ("FileBox 曾经打算做缩略图生成。", DONE),
    ("FileBox 没打算做缩略图生成。", DONE),
    ("FileBox 计划上线图片预览。", "FileBox 图片预览已修复。"),
    ("FileBox 待办。", "FileBox 已完成。"),
])
def test_ordinary_plans_different_topics_and_retrospectives_still_write(plan_text, later_text):
    with _env(_LLM()) as (conn, scratchpad, living, worker):
        plan = _add(conn, scratchpad, plan_text, age=1)
        if later_text:
            _add(conn, scratchpad, later_text)
        report = worker.run_consolidation()
        assert _item(report, plan)["decision"] == "written"
        assert _facts(living, LIBRARY)[0]["id"] == plan


def test_exploratory_plan_keeps_original_decision():
    with _env(_LLM()) as (conn, scratchpad, living, worker):
        plan = _add(conn, scratchpad, "FileBox 计划下周完成缩略图生成吗？", age=1)
        done = _add(conn, scratchpad, DONE)
        report = worker.run_consolidation()
        assert _item(report, plan)["decision"] == "exploratory"
        assert [f["id"] for f in _facts(living, LIBRARY)] == [done]


def test_completion_on_another_card_and_unconfirmed_subject_do_not_count():
    with _env(_LLM()) as (conn, scratchpad, living, worker):
        plan = _add(conn, scratchpad, PLAN, age=1)
        unrelated = _add(conn, scratchpad, "proj:device RiverLab 的缩略图生成已完成。")
        unconfirmed = _add(conn, scratchpad, "RiverLab 的缩略图生成已完成。")
        report = worker.run_consolidation()
        assert _item(report, unconfirmed)["reason"] == "model_no_subject_evidence"
        assert _item(report, plan)["decision"] == "written"
        assert [f["id"] for f in _facts(living, LIBRARY)] == [plan]
        assert [f["id"] for f in _facts(living, DEVICE)] == [unrelated]


def test_anchor_and_defer_policy_bypass_plan_check():
    llm = _LLM()
    with _env(llm) as (conn, scratchpad, living, worker):
        os.environ["CORTEX_UNANCHORED_EXPLICIT"] = "defer"
        free = _add(conn, scratchpad, PLAN, age=2)
        anchored = _add(conn, scratchpad, "proj:library " + PLAN, age=1)
        done = _add(conn, scratchpad, "proj:library " + DONE)
        report = worker.run_consolidation()
        assert _item(report, free)["reason"] == "anchor_missing"
        assert [fact["id"] for fact in _facts(living, LIBRARY)] == [anchored, done]
        assert not llm.calls


def test_attribute_conflict_and_explicit_supersession_keep_their_priority():
    with _env(_LLM()) as (conn, scratchpad, living, worker):
        old = _add(conn, scratchpad, "FileBox 附件大小限制为 20 MB。", age=3)
        worker.run_consolidation()
        new = _add(conn, scratchpad, "FileBox 附件大小限制为 50 MB。", age=2)
        assert _item(worker.run_consolidation(), new)["reason"] == "attribute_conflict"
        assert [f["id"] for f in _facts(living, LIBRARY)] == [old]
        plan = _add(conn, scratchpad, PLAN, age=1)
        done = _add(conn, scratchpad, DONE)
        conn.execute("UPDATE scratchpad_log SET supersedes_id = ? WHERE id = ?", (plan, done))
        conn.execute("UPDATE scratchpad_log SET supersedes_id = ? WHERE id = ?", (old, new))
        conn.commit()
        report = worker.run_consolidation()
        assert _item(report, plan)["decision"] == "superseded"
        assert _item(report, new)["decision"] == "written"
        assert [f["id"] for f in _facts(living, LIBRARY)] == [new, done]
