"""无锚点显式事实可暂缓归卡，保留草稿与原有分拣边界。"""
import json
import os

from baize.intelligence.recall_router import CognitiveRecallRouter
from tests import test_issue130_explicit_subject_routing as fixture

POLICY = "CORTEX_UNANCHORED_EXPLICIT"


def test_defer_skips_name_and_model_even_in_apply_and_leaves_drafts_recallable():
    for mode in ("log", "apply"):
        llm = fixture._LLM()
        with fixture._env(llm, mode) as (conn, sp, living, worker):
            os.environ[POLICY] = "defer"
            named = fixture._add(conn, sp, fixture.SUBJECT)
            middle = fixture._add(conn, sp, "北斗七号验收完成，关联 proj:library。", age=15)
            before = list(conn.iterdump())
            for dry_run in (True, False, False):
                report = worker.run_consolidation(dry_run=dry_run)
                summary = report["routing"]["summary"]
                assert summary["pending_reasons"] == {"anchor_missing": 2}
                assert summary["model_calls"] == 0 and llm.calls == []
                assert report["routing"]["card_suggestions"] == []
                for row in (named, middle):
                    fixture._assert_pending(conn, living, report, row, "anchor_missing")
                    item = fixture._item(report, row)
                    assert item["model_attempted"] is False and item["scores"] == []
                    assert "next_retry_at" not in item and "preview" not in item
                assert fixture._item(report, middle)["stale"] is True
                assert {entry["id"] for entry in report["skipped_explicit"]} == {named, middle}
                assert all("proj:" in entry["reason"] for entry in report["skipped_explicit"])
                assert all(entry["kind"] == "unrouted" for entry in report["skipped_explicit"])
                assert list(conn.iterdump()) == before and not os.path.exists(worker.archive_dir)
            result = CognitiveRecallRouter(conn).recall("北斗七号", scope="dm")
            assert result["provisional"] and result["source_log_ids"] == [middle]


def test_reserved_prefix_is_distinct_and_cannot_fall_through_to_another_card():
    llm = fixture._LLM()
    with fixture._env(llm) as (conn, sp, living, worker):
        os.environ[POLICY] = "defer"
        ids = [
            fixture._add(conn, sp, prefix + " " + fixture.SUBJECT)
            for prefix in ("proj:general_decisions", "【proj:GENERAL-DECISIONS】")
        ]
        report = worker.run_consolidation()
        assert report["routing"]["summary"]["pending_reasons"] == {"anchor_reserved": 2}
        for row in ids:
            fixture._assert_pending(conn, living, report, row, "anchor_reserved")
            assert fixture._item(report, row)["anchor"] == "reserved_anchor"
        assert llm.calls == [] and living.get_state("proj:general_decisions") is None
        assert {entry["id"] for entry in report["skipped_explicit"]} == set(ids)
        assert all(entry["kind"] == "unrouted" and "proj:" in entry["reason"] for entry in report["skipped_explicit"])
        assert report["routing"]["card_suggestions"] == []


def test_mixed_batch_keeps_normalized_anchors_and_existing_unresolved_reasons():
    with fixture._env(mode="log") as (conn, sp, living, worker):
        os.environ[POLICY] = "defer"
        living.update_decision(fixture.DEVICE, "家用主机", "现状", metadata={"aliases": ["shared"]})
        living.update_decision(fixture.OTHER, "备用工具", "现状", metadata={"aliases": ["Shared"]})
        known = fixture._add(conn, sp, "【proj:FILEBOX】验收通过？", age=20)
        unknown = fixture._add(conn, sp, "proj:missing 记录已确认。")
        ambiguous = fixture._add(conn, sp, "proj:shared 记录已确认。")
        missing = fixture._add(conn, sp, fixture.IMPLICIT)
        for dry_run in (True, False):
            report = worker.run_consolidation(dry_run=dry_run)
            item = fixture._item(report, known)
            assert item["via"] == "anchor" and item["target"] == fixture.LIBRARY
            assert item["decision"] == ("would_write" if dry_run else "written")
            assert fixture._item(report, unknown)["reason"] == "anchor_unknown"
            assert fixture._item(report, ambiguous)["reason"] == "anchor_ambiguous"
            assert fixture._item(report, missing)["reason"] == "anchor_missing"
            assert [s["ids"] for s in report["routing"]["card_suggestions"]] == [[unknown]]
            assert report["archived_logs"] == (0 if dry_run else 1)
        assert [f["id"] for f in fixture._facts(living, fixture.LIBRARY)] == [known]
        assert [r[0] for r in conn.execute("SELECT id FROM scratchpad_log ORDER BY id")] == [
            unknown, ambiguous, missing,
        ]


def test_source_scope_supersession_and_exploration_take_precedence():
    with fixture._env() as (conn, sp, living, worker):
        os.environ[POLICY] = "defer"
        group = fixture._add(conn, sp, "群内记录。", scope="group")
        unscoped = fixture._add(conn, sp, "来源未知。", scope=None)
        expired = fixture._add(conn, sp, "已失效。")
        old = fixture._add(conn, sp, "旧记录。")
        new = fixture._add(conn, sp, "新记录。")
        question = fixture._add(conn, sp, "这条需要保留吗？")
        conn.execute("UPDATE scratchpad_log SET expired_at = created_at WHERE id = ?", (expired,))
        conn.execute("UPDATE scratchpad_log SET supersedes_id = ? WHERE id = ?", (old, new))
        conn.commit()
        report = worker.run_consolidation()
        assert fixture._item(report, group)["reason"] == "source_scope_group"
        assert fixture._item(report, unscoped)["reason"] == "source_scope_unknown"
        assert fixture._item(report, expired)["decision"] == "superseded"
        assert fixture._item(report, old)["decision"] == "superseded"
        assert fixture._item(report, question)["decision"] == "exploratory"
        fixture._assert_pending(conn, living, report, new, "anchor_missing")


def test_defer_only_applies_to_explicit_facts_and_keeps_candidate_verification():
    llm = fixture._LLM()
    llm.answer = json.dumps({"is_fact": True, "entity": fixture.LIBRARY})
    with fixture._env(llm) as (conn, sp, living, worker):
        os.environ[POLICY] = "defer"
        explicit = fixture._add(conn, sp, fixture.SUBJECT)
        candidate = sp.append_log("s", "user", "一条没有卡名的候选事实。", source_scope="dm")
        sp.mark_judged(candidate, "candidate", 0.9, "batch_judge")
        conn.commit()
        report = worker.run_consolidation()
        assert fixture._item(report, explicit)["reason"] == "anchor_missing"
        assert fixture._item(report, candidate)["via"] == "verdict"
        assert [f["id"] for f in fixture._facts(living, fixture.LIBRARY)] == [candidate]
        assert len(llm.calls) == 1 and report["archived_logs"] == 1


def test_default_and_invalid_policy_preserve_model_routing_and_defer_freezes_retry():
    llm = fixture._LLM()
    with fixture._env(llm, "log") as (conn, sp, living, worker):
        os.environ.pop(POLICY, None)
        os.environ.pop("CORTEX_FACT_ROUTING", None)
        row = fixture._add(conn, sp, fixture.SUBJECT)
        logged = worker.run_consolidation()
        assert fixture._item(logged, row)["decision"] == "would_route"
        before = conn.execute("SELECT * FROM scratchpad_routing").fetchall()
        assert before and len(llm.calls) == 1
        os.environ[POLICY] = "defer"
        deferred = worker.run_consolidation()
        fixture._assert_pending(conn, living, deferred, row, "anchor_missing")
        assert conn.execute("SELECT * FROM scratchpad_routing").fetchall() == before
        assert len(llm.calls) == 1
        os.environ[POLICY] = "invalid"
        os.environ["CORTEX_FACT_ROUTING"] = "apply"
        applied = worker.run_consolidation()
        assert fixture._item(applied, row)["via"] == "model" and len(llm.calls) == 2
        assert [f["id"] for f in fixture._facts(living, fixture.LIBRARY)] == [row]


if __name__ == "__main__":
    for name, test in sorted(globals().items()):
        if name.startswith("test_"):
            test()
