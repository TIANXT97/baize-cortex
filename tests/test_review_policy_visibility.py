"""整理报告、启动摘要与健康检查应反映实际采用的路由策略。"""
import json
import logging
import os

import pytest
from fastapi.testclient import TestClient

from baize.core.consolidator import main
from baize.core.fact_router import ROUTING_ENV, UNANCHORED_ENV, fact_routing_mode, routing_policy
from baize.server.app import create_app
from baize.storage.db import init_db
from tests import test_issue130_explicit_subject_routing as fixture
from tests import test_issue138_conflict_routing as conflicts


@pytest.mark.parametrize("raw,effective,ignored", [
    (None, "log", None), ("", "log", None), ("log", "log", None), ("apply", "apply", None),
    ("APPLY", "log", "APPLY"), ("apply ", "log", "apply "),
])
def test_fact_policy_matches_actual_model_writes(raw, effective, ignored):
    with fixture._env(fixture._LLM()) as (conn, sp, living, worker):
        if raw is None:
            os.environ.pop(ROUTING_ENV)
        else:
            os.environ[ROUTING_ENV] = raw
        row = fixture._add(conn, sp, fixture.SUBJECT)
        report = worker.run_consolidation()
        assert report["routing"]["mode"] == fact_routing_mode() == effective
        assert report["routing"]["summary"]["policy"]["fact_routing"] == {
            "effective": effective, "env": raw, "ignored": ignored,
        }
        written = effective == "apply"
        assert fixture._item(report, row)["decision"] == ("written" if written else "would_route")
        assert bool(fixture._facts(living, fixture.LIBRARY)) == written


@pytest.mark.parametrize("raw,effective,ignored", [
    (None, "off", None), ("", "off", None), ("off", "off", None), ("defer", "defer", None),
    ("DEFER", "off", "DEFER"), (" defer ", "off", " defer "), ("defer ", "off", "defer "),
])
def test_only_exact_defer_stops_model_routing(raw, effective, ignored):
    llm = fixture._LLM()
    with fixture._env(llm) as (conn, sp, living, worker):
        if raw is not None:
            os.environ[UNANCHORED_ENV] = raw
        row = fixture._add(conn, sp, fixture.SUBJECT)
        report = worker.run_consolidation()
        assert report["routing"]["summary"]["policy"]["unanchored_explicit"] == {
            "effective": effective, "env": raw, "ignored": ignored,
        }
        if effective == "defer":
            fixture._assert_pending(conn, living, report, row, "anchor_missing")
            assert not llm.calls
        else:
            item = fixture._item(report, row)
            assert item["via"] == "model" and item["decision"] == "written"
            assert [fact["id"] for fact in fixture._facts(living, fixture.LIBRARY)] == [row]


def test_pending_backlog_uses_committed_attempts_and_preserves_retry_history():
    with fixture._env(fixture._LLM()) as (conn, sp, living, worker):
        conflicts._seed_card(living, conflicts.OLD_VALUE)
        row = fixture._add(conn, sp, conflicts.NEW_VALUE, age=0.28)
        for dry_run, attempts in ((False, 1), (True, 1), (False, 2)):
            summary = worker.run_consolidation(dry_run=dry_run)["routing"]["summary"]
            assert conn.execute("SELECT attempts FROM scratchpad_routing WHERE log_id=?", (row,)).fetchone() == (attempts,)
            assert summary["pending_backlog"] == {
                "total": 1,
                "by_reason": {"attribute_conflict": {
                    "count": 1, "oldest_age_days": 0.3, "repeated": int(attempts >= 2),
                    "first_attempt": int(attempts == 1), "resolved": None,
                }},
            }

        os.environ[UNANCHORED_ENV] = "defer"
        fixture._add(conn, sp, "北斗七号的缩略图更正已记录。", age=1.21)
        fixture._add(conn, sp, "另一条待分拣的记录。", created_at="invalid")
        fixture._add(conn, sp, "proj:missing 尚未建卡。", created_at="invalid")
        summary = worker.run_consolidation()["routing"]["summary"]
        assert summary["pending_reasons"] == {"anchor_missing": 3, "anchor_unknown": 1}
        assert summary["pending_backlog"] == {
            "total": 4,
            "by_reason": {
                "anchor_missing": {
                    "count": 3, "oldest_age_days": 1.2, "repeated": 1, "first_attempt": 2, "resolved": None,
                },
                "anchor_unknown": {
                    "count": 1, "oldest_age_days": None, "repeated": 0, "first_attempt": 1, "resolved": None,
                },
            },
        }


def test_empty_backlog_and_strict_warning_threshold_across_reasons():
    with fixture._env() as (conn, sp, _, worker):
        os.environ[UNANCHORED_ENV] = "defer"
        empty = worker.run_consolidation()["routing"]["summary"]
        assert empty["pending_backlog"] == {"total": 0, "by_reason": {}}
        assert empty["pending_reasons"] == {} and "backlog_warning" not in empty
        for index in range(20):
            fixture._add(conn, sp, f"第{index}项缩略图更正已记录。")
        at_limit = worker.run_consolidation()["routing"]["summary"]
        assert at_limit["pending"] == 20 and "backlog_warning" not in at_limit
        fixture._add(conn, sp, "proj:missing 仍待建卡。")
        over = worker.run_consolidation()["routing"]["summary"]
        assert over["pending_reasons"] == {"anchor_missing": 20, "anchor_unknown": 1}
        assert over["pending_backlog"]["total"] == over["pending"] == 21
        assert over["backlog_warning"] is True


def test_health_and_startup_show_ignored_values(monkeypatch, caplog):
    monkeypatch.setenv(ROUTING_ENV, "APPLY")
    monkeypatch.setenv(UNANCHORED_ENV, "DEFER")
    with caplog.at_level(logging.INFO), TestClient(create_app(":memory:")) as client:
        health = client.get("/health").json()
        assert health["status"] == "ok"
        assert health["routing_policy"] == {
            "fact_routing": {"env": "APPLY", "effective": "log", "ignored": "APPLY"},
            "unanchored_explicit": {"env": "DEFER", "effective": "off", "ignored": "DEFER"},
        }
        assert "routing=log unanchored=off" in caplog.text
        assert "ignored CORTEX_FACT_ROUTING='APPLY'" in caplog.text
        assert "ignored CORTEX_UNANCHORED_EXPLICIT='DEFER'" in caplog.text
        monkeypatch.setenv(UNANCHORED_ENV, "defer")
        assert client.get("/health").json()["routing_policy"] == routing_policy()


def test_cli_summary_matches_report_and_quotes_ignored_values(monkeypatch, tmp_path, capsys):
    db = str(tmp_path / "review.db")
    init_db(db).close()
    monkeypatch.setenv(ROUTING_ENV, "apply")
    monkeypatch.setenv(UNANCHORED_ENV, " defer ")
    assert main(["--db", db, "--dry-run", "--no-llm"]) == 0
    output = capsys.readouterr()
    assert "routing=apply unanchored=off" in output.err and "llm=disabled" in output.err
    assert "ignored CORTEX_UNANCHORED_EXPLICIT=' defer '" in output.err
    assert json.loads(output.out)["routing"]["summary"]["policy"] == routing_policy()
