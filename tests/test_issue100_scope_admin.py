"""Issue #100 phase 2: read-only scope review and explicit unknown-row backfill."""

import logging
import os
import tempfile

from fastapi.testclient import TestClient

from baize.server.app import create_app


def _insert_row(conn, session_id, raw_text, source_scope, phase_hint, age_modifier="-1 days", category=None, reason=None):
    cursor = conn.execute(
        "INSERT INTO scratchpad_log "
        "(session_id, role, raw_text, source_scope, phase_hint, created_at, category, reason) "
        "VALUES (?, 'user', ?, ?, ?, datetime('now', ?), ?, ?)",
        (session_id, raw_text, source_scope, phase_hint, age_modifier, category, reason),
    )
    return cursor.lastrowid


def test_scope_stats_cover_scope_phase_and_age_buckets_without_text():
    with tempfile.TemporaryDirectory() as directory:
        app = create_app(os.path.join(directory, "test.db"), os.path.join(directory, "cold"))
        with TestClient(app) as client:
            conn = app.state.conn
            _insert_row(conn, "dm-approval-7", "secret body 7", "dm", "approval", "-7 days")
            _insert_row(conn, "dm-candidate-8", "secret body 8", "dm", "candidate", "-8 days")
            _insert_row(
                conn, "group-explicit-30", "secret body 30", "group", "explicit_addition", "-30 days"
            )
            _insert_row(conn, "unknown-approval-31", "secret body 31", None, "approval", "-31 days")
            _insert_row(conn, "group-ordinary", "secret ordinary body", "group", None, "-1 days")
            _insert_row(conn, "dm-other", "secret body other", "dm", "", "-1 days")
            conn.commit()

            response = client.get("/v1/admin/scratchpad/scope-stats")

        assert response.status_code == 200, response.text
        result = response.json()
        assert result["total_count"] == 6
        assert result["promotable_count"] == 2
        assert result["isolated_count"] == 2
        assert len(result["buckets"]) == 45
        counts = {
            (item["source_scope"], item["phase_hint"], item["age_bucket"]): item["count"]
            for item in result["buckets"]
        }
        assert counts[("dm", "approval", "le_7_days")] == 1
        assert counts[("dm", "candidate", "8_30_days")] == 1
        assert counts[("group", "explicit_addition", "8_30_days")] == 1
        assert counts[(None, "approval", "over_30_days")] == 1
        assert counts[("group", None, "le_7_days")] == 1
        assert counts[("dm", "other", "le_7_days")] == 1
        assert "secret body" not in response.text


def test_scope_review_lists_only_unknown_phase_rows_and_paginates_preview():
    with tempfile.TemporaryDirectory() as directory:
        app = create_app(os.path.join(directory, "test.db"), os.path.join(directory, "cold"))
        with TestClient(app) as client:
            conn = app.state.conn
            first_id = _insert_row(
                conn, "review-1", "A" * 250, None, "approval", category="fact", reason="review reason"
            )
            _insert_row(conn, "ordinary", "ordinary body", None, None)
            _insert_row(conn, "dm", "dm body", "dm", "candidate")
            _insert_row(conn, "group", "group body", "group", "approval")
            second_id = _insert_row(conn, "review-2", "second review", None, "explicit_addition")
            conn.commit()

            first_page = client.get("/v1/admin/scratchpad/scope-review?limit=1&offset=0")
            second_page = client.get("/v1/admin/scratchpad/scope-review?limit=1&offset=1")
            invalid_page = client.get("/v1/admin/scratchpad/scope-review?limit=0")

        assert first_page.status_code == second_page.status_code == 200
        assert invalid_page.status_code == 422
        first = first_page.json()
        second = second_page.json()
        assert first["total_count"] == second["total_count"] == 2
        assert [item["id"] for item in first["items"]] == [first_id]
        assert [item["id"] for item in second["items"]] == [second_id]
        assert first["items"][0]["preview"] == "A" * 200
        assert len(first["items"][0]["preview"]) == 200
        assert first["items"][0]["category"] == "fact"
        assert first["items"][0]["reason"] == "review reason"


def test_scope_backfill_defaults_to_dry_run_and_only_updates_unknown_phase_rows(monkeypatch, caplog):
    monkeypatch.setenv("CORTEX_AGENT_TOKENS", "tok:reviewer")
    with tempfile.TemporaryDirectory() as directory:
        app = create_app(os.path.join(directory, "test.db"), os.path.join(directory, "cold"))
        with TestClient(app) as client:
            conn = app.state.conn
            eligible = _insert_row(conn, "eligible", "E" * 250, None, "approval")
            already_dm = _insert_row(conn, "already-dm", "dm body", "dm", "candidate")
            already_group = _insert_row(conn, "already-group", "group body", "group", "approval")
            no_phase = _insert_row(conn, "no-phase", "ordinary", None, None)
            empty_phase = _insert_row(conn, "empty-phase", "empty", None, " ")
            conn.commit()
            headers = {"Authorization": "Bearer tok"}
            missing_id = eligible + 999

            dry_run = client.post(
                "/v1/admin/scratchpad/scope-backfill",
                json={"ids": [eligible, already_dm, already_group, no_phase, empty_phase, missing_id], "scope": "dm"},
                headers=headers,
            )
            unchanged = conn.execute(
                "SELECT source_scope FROM scratchpad_log WHERE id = ?", (eligible,)
            ).fetchone()[0]
            wrong_scope = client.post(
                "/v1/admin/scratchpad/scope-backfill",
                json={"ids": [eligible], "scope": "group"},
                headers=headers,
            )

            caplog.set_level(logging.INFO)
            executed = client.post(
                "/v1/admin/scratchpad/scope-backfill",
                json={
                    "ids": [eligible, eligible, already_dm, already_group, no_phase, empty_phase, missing_id],
                    "scope": "dm",
                    "dry_run": False,
                },
                headers=headers,
            )
            repeated = client.post(
                "/v1/admin/scratchpad/scope-backfill",
                json={"ids": [eligible], "scope": "dm", "dry_run": False},
                headers=headers,
            )
            scopes = conn.execute(
                "SELECT id, source_scope FROM scratchpad_log WHERE id IN (?, ?, ?, ?, ?) ORDER BY id",
                (eligible, already_dm, already_group, no_phase, empty_phase),
            ).fetchall()

        assert dry_run.status_code == 200, dry_run.text
        dry = dry_run.json()
        assert dry["dry_run"] is True
        assert dry["results"][0] == {
            "id": eligible,
            "status": "would_update",
            "phase_hint": "approval",
            "preview_length": 200,
        }
        assert [item["reason"] for item in dry["results"][1:]] == [
            "source_scope_already_dm",
            "source_scope_already_group",
            "phase_hint_empty",
            "phase_hint_empty",
            "not_found",
        ]
        assert unchanged is None
        assert wrong_scope.status_code == 422

        assert executed.status_code == 200, executed.text
        execution = executed.json()
        assert execution["updated_count"] == 1
        assert [item["status"] for item in execution["results"]] == [
            "updated", "rejected", "rejected", "rejected", "rejected", "rejected", "rejected",
        ]
        assert execution["results"][1]["reason"] == "duplicate_id"
        assert repeated.json()["results"][0]["reason"] == "source_scope_already_dm"
        assert scopes == [
            (eligible, "dm"),
            (already_dm, "dm"),
            (already_group, "group"),
            (no_phase, None),
            (empty_phase, None),
        ]
        assert "scratchpad_scope_backfill actor=reviewer" in caplog.text
        assert "updated=1" in caplog.text
