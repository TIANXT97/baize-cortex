"""Issue #64:只读抽样、完整分母与启用判据。"""
import json
import os
import tempfile

import pytest

from baize.core.scratchpad import ScratchpadManager
from baize.intelligence.batch_judge import _VERIFY_PROMPT
from baize.intelligence.judge_eval import _samples, evaluate, export_dataset, rescore, score_trial, write_private_json
from baize.storage.db import init_db


def _dataset():
    kinds = ["decision", "fact", "plan", "chitchat", "config"]
    phases = ["decision_approved", "exploration", "exploration", "chitchat", "chitchat"]
    return {
        "annotation": {"status": "reviewed", "reviewer": "test-fixture"},
        "samples": [
            {"id": i + 1, "session_id": f"s{i // 20}", "text": f"样本{i}",
             "kind": kinds[i % 5], "expected_phase": phases[i % 5]}
            for i in range(50)
        ],
    }


class _Echo:
    model = "test-model"

    def __init__(self, dataset, bad_plan=False, broken=False):
        self.rows = {row["id"]: row for row in dataset["samples"]}
        self.bad_plan = bad_plan
        self.broken = broken

    def chat(self, system, user):
        if self.broken:
            return "not JSON"
        if system == _VERIFY_PROMPT:
            return json.dumps([{"id": row["id"], "verified": True} for row in json.loads(user)])
        values = []
        for row in json.loads(user):
            expected = self.rows[row["id"]]
            phase = "decision_approved" if self.bad_plan and expected["kind"] == "plan" else expected["expected_phase"]
            values.append({"id": row["id"], "phase": phase, "noul": 0.5, "confidence": 0.99})
        return json.dumps(values)


def test_export_is_read_only_reproducible_and_requires_annotation():
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "source.db")
        conn = init_db(path)
        try:
            sp = ScratchpadManager(conn)
            for i in range(110):
                sp.append_log(f"s{i // 20}", "user", f"样本{i}")
            conn.execute("UPDATE scratchpad_log SET created_at = '2026-10-25 00:00:00'")
            conn.commit()
            before = conn.execute("SELECT * FROM scratchpad_log ORDER BY id").fetchall()
            one = export_dataset(path, "2026-10-20 00:00:00", "2026-10-27 00:00:00")
            two = export_dataset(path, "2026-10-20 00:00:00", "2026-10-27 00:00:00")
            assert one["samples"] == two["samples"]
            assert len(one["samples"]) == 100 and one["sampling"]["population"] == 110
            assert one["annotation"]["status"] == "unreviewed"
            assert all(row["expected_phase"] is None for row in one["samples"])
            assert conn.execute("SELECT * FROM scratchpad_log ORDER BY id").fetchall() == before
            assert not [name for name in os.listdir(directory) if ".bak-" in name]
        finally:
            conn.close()


def test_activation_requires_review_and_all_trials_pass():
    data = _dataset()
    report = evaluate(data, _Echo(data))
    assert report["judge_gate_passed"] is True and report["blockers"] == []
    assert report["authority_pooled"] == {"tp": 30, "fp": 0, "precision": 1.0}
    assert all(trial["phase_accuracy"] == 1 for trial in report["trials"])
    assert all(trial["clear"] == {"total": 50, "correct": 50, "accuracy": 1} for trial in report["trials"])
    assert all(trial["boundary"] == {"total": 0, "accepted": 0, "accuracy": None} for trial in report["trials"])
    assert all(trial["verify_calls"] == 5 and trial["verify_downgraded"] == 0 for trial in report["trials"])
    data["annotation"]["status"] = "unreviewed"
    unreviewed = evaluate(data, _Echo(data))
    assert unreviewed["judge_gate_passed"] is False
    assert unreviewed["dataset_sha256"] == report["dataset_sha256"]
    assert unreviewed["annotation_sha256"] != report["annotation_sha256"]
    data["annotation"]["status"] = "reviewed"
    contaminated = evaluate(data, _Echo(data, bad_plan=True))
    assert contaminated["judge_gate_passed"] is False
    assert all(trial["authority"]["fp"] == 10 for trial in contaminated["trials"])
    assert contaminated["authority_pooled"]["fp"] == 30
    assert any("权威通道" in blocker for blocker in contaminated["blockers"])


@pytest.mark.parametrize("row", [
    {"id": 1, "session_id": "s0", "text": "缺 expected_phase", "accepted_phases": ["exploration"]},
    {"id": 1, "session_id": "s0", "text": "未知 phase", "expected_phase": "exploration",
     "accepted_phases": ["exploration", "future_phase"]},
    {"id": 1, "session_id": "s0", "text": "未包含 expected_phase", "expected_phase": "exploration",
     "accepted_phases": ["chitchat"]},
    {"id": 1, "session_id": "s0", "text": "不是数组", "expected_phase": "exploration",
     "accepted_phases": "exploration"},
])
def test_accepted_phases_must_be_valid_and_contain_expected_phase(row):
    with pytest.raises(ValueError):
        _samples({"samples": [row]})


def test_score_trial_reports_clear_and_boundary_metrics():
    samples = [
        {"id": 1, "expected_phase": "exploration"},
        {"id": 2, "expected_phase": "chitchat"},
        {"id": 3, "expected_phase": "chitchat", "accepted_phases": ["chitchat", "exploration"]},
        {"id": 4, "expected_phase": "chitchat", "accepted_phases": ["chitchat"]},
    ]
    predictions = [
        {"id": 1, "phase": "exploration", "confidence": 0.5},
        {"id": 2, "phase": "exploration", "confidence": 0.5},
        {"id": 3, "phase": "exploration", "confidence": 0.5},
        {"id": 4, "phase": "exploration", "confidence": 0.5},
    ]
    result = score_trial(samples, predictions)
    assert result["phase_accuracy"] == 0.25
    assert result["clear"] == {"total": 2, "correct": 1, "accuracy": 0.5}
    assert result["boundary"] == {"total": 2, "accepted": 1, "accuracy": 0.5}


def test_boundary_alternatives_do_not_block_clear_accuracy_gate():
    data = _dataset()
    boundary_ids = set()
    for row in data["samples"]:
        if row["expected_phase"] == "chitchat" and len(boundary_ids) < 13:
            row["accepted_phases"] = ["chitchat", "exploration"]
            boundary_ids.add(row["id"])

    class AcceptedBoundaryAlternative(_Echo):
        def chat(self, system, user):
            values = json.loads(super().chat(system, user))
            for value in values:
                if value["id"] in boundary_ids:
                    value["phase"] = "exploration"
            return json.dumps(values)

    report = evaluate(data, AcceptedBoundaryAlternative(data))
    assert report["judge_gate_passed"] is True
    assert all(trial["phase_accuracy"] == 0.74 for trial in report["trials"])
    assert all(trial["clear"] == {"total": 37, "correct": 37, "accuracy": 1} for trial in report["trials"])
    assert all(trial["boundary"] == {"total": 13, "accepted": 13, "accuracy": 1} for trial in report["trials"])


def test_clear_accuracy_below_95_percent_still_blocks():
    data = _dataset()
    wrong_ids = set(sorted(row["id"] for row in data["samples"] if row["expected_phase"] == "exploration")[:3])

    class ClearErrors(_Echo):
        def chat(self, system, user):
            values = json.loads(super().chat(system, user))
            for value in values:
                if value["id"] in wrong_ids:
                    value["phase"] = "chitchat"
            return json.dumps(values)

    report = evaluate(data, ClearErrors(data))
    assert report["judge_gate_passed"] is False
    assert all(trial["clear"] == {"total": 50, "correct": 47, "accuracy": 0.94} for trial in report["trials"])
    assert report["blockers"] == ["尚未证明每轮明确项相态准确率均达到 95%"]


def test_rescore_replays_verification_downgrades_and_counts():
    data = _dataset()

    class DowngradeAuthorities(_Echo):
        def chat(self, system, user):
            if system == _VERIFY_PROMPT:
                return json.dumps([
                    {"id": row["id"], "verified": False, "phase": "exploration"}
                    for row in json.loads(user)
                ])
            return super().chat(system, user)

    captured = evaluate(data, DowngradeAuthorities(data))
    replay = rescore(data, captured)

    assert replay["prediction_source"] == "captured; no model calls"
    for trial, original in zip(replay["trials"], captured["trials"]):
        assert trial["predictions"] == original["predictions"]
        assert trial["verify_calls"] == original["verify_calls"] == 5
        assert trial["verify_downgraded"] == original["verify_downgraded"] == 10


def test_pooled_authority_precision_allows_none_in_one_round_when_other_rounds_have_tp():
    data = _dataset()

    class FirstRoundHasNoAuthorityPredictions(_Echo):
        judge_batches = 0

        def chat(self, system, user):
            response = super().chat(system, user)
            if system == _VERIFY_PROMPT:
                return response
            self.judge_batches += 1
            if self.judge_batches <= 5:
                values = json.loads(response)
                for value in values:
                    if value["phase"] in {"decision_approved", "rejection"}:
                        value["confidence"] = 0.5
                return json.dumps(values)
            return response

    report = evaluate(data, FirstRoundHasNoAuthorityPredictions(data))

    assert report["judge_gate_passed"] is True
    assert report["trials"][0]["authority"]["precision"] is None
    assert report["authority_pooled"] == {"tp": 20, "fp": 0, "precision": 1.0}
    assert not any("全部轮次都没有权威预测" in blocker for blocker in report["blockers"])


def test_pooled_authority_precision_blocks_when_all_rounds_have_zero_tp():
    data = _dataset()

    class NoAuthorityPredictions(_Echo):
        def chat(self, system, user):
            response = super().chat(system, user)
            if system == _VERIFY_PROMPT:
                return response
            values = json.loads(response)
            for value in values:
                if value["phase"] in {"decision_approved", "rejection"}:
                    value["confidence"] = 0.5
            return json.dumps(values)

    report = evaluate(data, NoAuthorityPredictions(data))

    assert report["judge_gate_passed"] is False
    assert report["authority_pooled"] == {"tp": 0, "fp": 0, "precision": None}
    assert "全部轮次都没有权威预测,不能据此声称精确率 100%" in report["blockers"]


def test_annotation_digest_includes_accepted_phases():
    data = _dataset()
    original = evaluate(data, _Echo(data))
    row = data["samples"][0]
    row["accepted_phases"] = [row["expected_phase"], "exploration"]
    updated = evaluate(data, _Echo(data))
    assert updated["dataset_sha256"] == original["dataset_sha256"]
    assert updated["annotation_sha256"] != original["annotation_sha256"]


def test_failed_batches_stay_in_denominator_and_do_not_claim_perfect_precision():
    data = _dataset()
    report = evaluate(data, _Echo(data, broken=True))
    assert report["judge_gate_passed"] is False
    assert all(trial["coverage"] == 0 and trial["phase_accuracy"] == 0 for trial in report["trials"])
    assert all(trial["authority"]["precision"] is None for trial in report["trials"])


def test_opposite_authority_direction_blocks_even_with_98_percent_accuracy():
    data = _dataset()

    class Opposite(_Echo):
        def chat(self, system, user):
            values = json.loads(super().chat(system, user))
            for row in values:
                if row["id"] == 1:
                    row["phase"] = "rejection"
            return json.dumps(values)

    report = evaluate(data, Opposite(data))
    assert report["judge_gate_passed"] is False
    assert all(trial["phase_accuracy"] == 0.98 for trial in report["trials"])
    assert all(trial["authority"]["wrong_phase"] == 1 for trial in report["trials"])


def test_empty_baseline_does_not_claim_agreement_with_later_success():
    data = _dataset()

    class FirstTrialFails(_Echo):
        calls = 0

        def chat(self, system, user):
            self.calls += 1
            return "invalid" if self.calls <= 5 else super().chat(system, user)

    report = evaluate(data, FirstTrialFails(data))
    assert report["trials"][0]["coverage"] == 0
    assert report["trials"][1]["coverage"] == 1
    assert report["trials"][1]["phase_agreement_with_base"] is None
    assert report["trials"][1]["agreement_compared_count"] == 0
    assert report["judge_gate_passed"] is False


def test_rescore_reuses_predictions_but_rejects_changed_samples_or_protocol():
    data = _dataset()
    data["annotation"]["status"] = "unreviewed"
    captured = evaluate(data, _Echo(data))
    data["annotation"]["status"] = "reviewed"
    replay = rescore(data, captured)
    assert replay["judge_gate_passed"] is True
    assert replay["prediction_source"] == "captured; no model calls"
    for trial, original in zip(replay["trials"], captured["trials"]):
        assert trial["predictions"] == original["predictions"]
        assert trial["verify_calls"] == original["verify_calls"]
        assert trial["verify_downgraded"] == original["verify_downgraded"]
        assert trial["model_calls"] == original["model_calls"]
    data["samples"][0]["accepted_phases"] = [data["samples"][0]["expected_phase"], "exploration"]
    replay_with_boundary = rescore(data, captured)
    assert replay_with_boundary["trials"][0]["boundary"]["total"] == 1
    data["samples"][0]["text"] += "changed"
    try:
        rescore(data, captured)
    except ValueError:
        pass
    else:
        raise AssertionError("改过的样本仍复用了旧预测")
    data["samples"][0]["text"] = "样本0"
    captured["protocol"]["max_text_chars"] = 100
    try:
        rescore(data, captured)
    except ValueError:
        pass
    else:
        raise AssertionError("改过的协议仍复用了旧预测")


def test_private_outputs_are_owner_only_and_never_overwrite_labels():
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "labels.json")
        write_private_json(path, {"reviewer": "original"})
        if os.name != "nt":
            assert os.stat(path).st_mode & 0o777 == 0o600
        try:
            write_private_json(path, {"reviewer": "replacement"})
        except FileExistsError:
            pass
        else:
            raise AssertionError("已复核的标注文件被覆盖")
        with open(path, encoding="utf-8") as stream:
            assert json.load(stream)["reviewer"] == "original"


if __name__ == "__main__":
    test_export_is_read_only_reproducible_and_requires_annotation()
    test_activation_requires_review_and_all_trials_pass()
    test_failed_batches_stay_in_denominator_and_do_not_claim_perfect_precision()
    test_opposite_authority_direction_blocks_even_with_98_percent_accuracy()
    test_empty_baseline_does_not_claim_agreement_with_later_success()
    test_rescore_reuses_predictions_but_rejects_changed_samples_or_protocol()
    test_private_outputs_are_owner_only_and_never_overwrite_labels()
    print("Issue #64 只读评测与启用判据测试通过")
