"""Issue #100 final phase: source-aware scratchpad retention and purge preview."""

import os
import tempfile

from fastapi.testclient import TestClient

from baize.core.scratchpad import ScratchpadManager
from baize.server.app import create_app


def _insert(conn, session_id, raw_text, scope, phase_hint=None, age_days=31, judge_status=None):
    row_id = ScratchpadManager(conn).append_log(
        session_id,
        "user",
        raw_text,
        phase_hint=phase_hint,
        source_scope=scope,
    )
    conn.execute(
        "UPDATE scratchpad_log SET created_at = datetime('now', ?), judge_status = ? WHERE id = ?",
        (f"-{age_days} days", judge_status, row_id),
    )
    conn.commit()
    return row_id


def test_default_30_day_purge_is_source_aware_and_dry_run_does_not_delete():
    with tempfile.TemporaryDirectory() as directory:
        app = create_app(os.path.join(directory, "test.db"), os.path.join(directory, "cold"))
        with TestClient(app) as client:
            conn = app.state.conn
            old_group_phase = _insert(conn, "old-group-phase", "old group phase", "group", "approval")
            old_unknown_phase = _insert(conn, "old-unknown-phase", "old unknown phase", None, "candidate")
            old_unknown_pending = _insert(
                conn, "old-unknown-pending", "old unknown pending", None, judge_status="pending"
            )
            old_dm_phase = _insert(conn, "old-dm-phase", "old dm phase", "dm", "approval")
            old_dm_pending = _insert(
                conn, "old-dm-pending", "old dm pending", "dm", judge_status="pending"
            )
            old_dm_plain = _insert(conn, "old-dm-plain", "old dm ordinary", "dm", age_days=31)
            recent_dm_phase = _insert(
                conn, "recent-dm-phase", "recent dm phase", "dm", "approval", age_days=29
            )
            recent_group_phase = _insert(
                conn, "recent-group-phase", "recent group phase", "group", "approval", age_days=29
            )
            recent_unknown_pending = _insert(
                conn, "recent-unknown-pending", "recent unknown pending", None,
                age_days=29, judge_status="pending",
            )
            recent_dm_plain = _insert(conn, "recent-dm-plain", "recent dm ordinary", "dm", age_days=29)
            before_ids = [row[0] for row in conn.execute("SELECT id FROM scratchpad_log ORDER BY id")]

            response = client.post("/v1/admin/purge-scratchpad", json={})

            after_ids = [row[0] for row in conn.execute("SELECT id FROM scratchpad_log ORDER BY id")]

        assert response.status_code == 200, response.text
        report = response.json()
        assert report["dry_run"] is True
        assert report["retention_days"] == 30
        assert report["cutoff_source"] == "default_retention"
        assert report["ids"] == [old_group_phase, old_unknown_phase, old_unknown_pending, old_dm_plain]
        assert report["protected_pending"] == 2
        assert report["matched_by_source_scope"] == {"dm": 1, "group": 1, "unknown": 2}
        assert after_ids == before_ids
        assert old_dm_phase not in report["ids"]
        assert old_dm_pending not in report["ids"]
        assert all(
            row_id not in report["ids"]
            for row_id in (recent_dm_phase, recent_group_phase, recent_unknown_pending, recent_dm_plain)
        )
