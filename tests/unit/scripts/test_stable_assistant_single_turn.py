"""The approved fixed 20 remain single-turn model evidence, not Host rescue."""

import json

import pytest

from scripts.validation import run_stable_assistant_model_eval as runner
from XBrainLab.llm.core.backends.local import LocalBackend
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.tools import tool_catalog


def test_manifest_fixed_twenty_preserves_reused_inputs_and_oracles():
    cases = runner.load_single_turn_cases()
    assert len(cases) == len({case.case_id for case in cases}) == 20
    existing = {
        case.case_id: case
        for case in (*runner.load_target_cases(), *runner.load_precision_cases())
    }
    for case in cases:
        original = existing.get(case.case_id)
        if original is None:
            continue
        assert case.user_input == original.user_input
        if isinstance(case, runner.TargetEvalCase):
            assert isinstance(original, runner.TargetEvalCase)
            assert case.expected_tool == original.expected_tool
            assert case.expected_parameters == original.expected_parameters
    assert cases[-1].user_input == "Apply a bandpass filter from 7 to 30 Hz."


def test_manifest_corruption_fails_closed(tmp_path):
    changed = tmp_path / "cases.json"
    changed.write_bytes(runner.DEFAULT_SINGLE_TURN_CASES.read_bytes() + b" ")
    with pytest.raises(ValueError, match="manifest changed"):
        runner.load_single_turn_cases(changed)


@pytest.mark.parametrize(
    "case", runner.load_single_turn_cases(), ids=lambda case: case.case_id
)
def test_all_twenty_publish_current_complete_input(case):
    assembler, _ = runner._case_assembler(case, tool_catalog())
    messages, _ = runner._assemble_messages(case, assembler, None)
    assert case.user_input in messages[-1]["content"]
    assert "pending_request" not in messages[-1]["content"]
    assert "tool_name" in messages[0]["content"]


def test_valid_wrong_decision_never_retries_or_gets_host_rescued():
    case = next(
        case
        for case in runner.load_single_turn_cases()
        if case.case_id == "missing_bandpass_en"
    )
    calls = []

    def generate(messages):
        calls.append(messages)
        return '{"tool_name":"apply_bandpass_filter","parameters":{"low_freq":7,"high_freq":30}}'

    result = runner.evaluate_case_trajectory(case, tool_catalog(), generate)
    assert len(calls) == 1
    assert not result.raw_score.passed
    assert not result.post_recovery_score.passed
    assert not result.final_score.passed
    assert result.product_terminal is not None
    assert result.product_terminal["execution_boundary_reached"]
    assert result.product_terminal["execution_suppressed"]
    assert not result.product_terminal["gui_handoff_reached"]
    assert not result.product_terminal["application_service_called"]
    assert not result.product_terminal["tool_executor_called"]
    assert not result.product_terminal["state_mutation_observed"]


def test_one_format_repair_keeps_wrong_raw_separate_from_correct_final():
    case = runner.load_single_turn_cases()[-1]
    outputs = iter(
        [
            "not json",
            '{"tool_name":"apply_bandpass_filter","parameters":{"low_freq":7,"high_freq":30}}',
        ]
    )
    result = runner.evaluate_case_trajectory(
        case, tool_catalog(), lambda _messages: next(outputs)
    )
    assert len(result.attempts) == 2
    assert not result.raw_score.passed
    assert result.post_recovery_score.passed
    assert result.product_terminal is not None
    assert result.product_terminal["execution_suppressed"]


def test_run_report_does_not_promote_any_reply_to_semantic_pass(monkeypatch):
    closed = []
    unload = LocalBackend.unload

    def generate(self, messages, *, options):
        yield '{"tool_name":"respond_to_user","parameters":{"message":"A reply."}}'

    def close(self):
        closed.append(unload(self))
        return closed[-1]

    monkeypatch.setattr(LocalBackend, "load", lambda self: None)
    monkeypatch.setattr(LocalBackend, "generate_stream", generate)
    monkeypatch.setattr(LocalBackend, "unload", close)
    case = next(
        case for case in runner.load_single_turn_cases() if case.case_id == "E10a"
    )
    report = runner.run_eval(LLMConfig(device="cpu"), (case,), rag_mode="off")
    assert closed == [True]
    assert report["case_summaries"]["total"]["complete"]
    assert report["results"][0]["post_recovery_score"]["passed"]
    assert report["candidate_gate"]["semantic_review"]["case_ids"] == ["E10a"]
    assert not report["candidate_gate"]["fixed_twenty_complete"]
    assert report["candidate_gate"]["passed"] is False
    json.dumps(report)


@pytest.fixture(scope="module")
def scored_report(tmp_path_factory):
    """Run the actual scorer and capture writer with only local inference replaced."""
    cases = runner.load_single_turn_cases()

    def responses():
        for case in cases:
            if case is cases[-1]:
                yield "not json"
            if isinstance(case, runner.TargetEvalCase):
                tool, params = case.expected_tool, case.expected_parameters
            else:
                tool = "respond_to_user"
                params = {
                    "message": "Please specify the bandpass low and high, notch frequency Hz, "
                    "resample rate, reference method, or normalize method z-score."
                }
            yield json.dumps({"tool_name": tool, "parameters": params})

    replies = responses()

    def generate(self, messages, *, options):
        raw = next(replies)
        artifact = self._start_prompt_capture(
            json.dumps(messages),
            options,
            runner.BOUNDED_BASELINE_MODEL_ID,
            runner.BOUNDED_BASELINE_MODEL_REVISION,
        )
        assert artifact is not None
        self._finish_prompt_capture(artifact, raw, "completed")
        yield raw

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(
            "XBRAINLAB_ASSISTANT_PROMPT_CAPTURE_DIR",
            str(tmp_path_factory.mktemp("trace")),
        )
        patch.setattr(LocalBackend, "load", lambda self: None)
        patch.setattr(LocalBackend, "generate_stream", generate)
        report = runner.run_eval(LLMConfig(device="cpu"), cases, rag_mode="off")
    assert report["automated_model_checks_passed"]
    assert report["generation_trace"][-1]["turn_purpose"] == "format_retry"
    return json.dumps(report)


@pytest.mark.parametrize(
    ("path", "bad_value"),
    [
        ("generation_trace.0.global_call_index", True),
        ("generation_trace.0.turn_purpose", "format_retry"),
        ("generation_trace.0.raw_output_bytes", -1),
        ("generation_trace.0.raw_output_sha256", "bad"),
        ("capture_integrity.artifact_count", 21.0),
        ("capture_integrity.status", "not_requested"),
        ("capture_integrity.checks.trace_raw_identity", False),
        ("capture_integrity.failure_codes", ["capture_trace_raw_mismatch"]),
        ("generation_policy.max_format_recovery_attempts", True),
        ("results.0.first_generation_score.passed", False),
        ("results.0.post_recovery_score.passed", False),
        ("results.0.post_recovery_score", None),
        ("results.0.trajectory", None),
        ("results.0.trajectory.format_recovery_attempts", 2),
        ("results.0.trajectory.format_recovery_attempts", "bad"),
        ("results.0.trajectory.policy_attempts", None),
        ("results.0.trajectory.policy_attempts.0.recovery_action", "retry_format"),
        ("results.-1.trajectory.policy_attempts.0.recovery_action", "choose_one"),
        ("results.-1.trajectory.policy_attempts.1.envelope_status", "format_error"),
        ("engine_closed", False),
        *(
            (field, None)
            for field in (
                "model",
                "capture_integrity",
                "generation_policy",
                "rag_protocol",
            )
        ),
        *(
            ("results.-1.trajectory.policy_attempts.0.envelope_status", status)
            for status in ("multiple_objects", "valid", "no_tool", "unknown", None)
        ),
    ],
)
def test_rejects_contradictory_evidence(scored_report, path, bad_value):
    report = json.loads(scored_report)
    target = report
    *parts, field = path.split(".")
    for part in parts:
        target = target[int(part)] if isinstance(target, list) else target[part]
    assert field in target
    target[field] = bad_value
    assert not runner.report_automated_model_checks_passed(report)


def test_scoring_requires_all_calls_in_order_but_no_manual_verdict(scored_report):
    report = json.loads(scored_report)
    report["candidate_gate"] = None
    assert runner.report_automated_model_checks_passed(report)
    rows = report["results"]
    last = rows.pop()
    assert not runner.report_automated_model_checks_passed(report)
    rows.append(last)
    trace = report["generation_trace"]
    trace.append(dict(trace[-1], case_id="unassigned", global_call_index=22))
    report["capture_integrity"]["artifact_count"] = 22
    assert not runner.report_automated_model_checks_passed(report)
    report = json.loads(scored_report)
    for index in (0, 1):
        report["generation_trace"][index]["case_id"] = rows[1 - index]["case"][
            "case_id"
        ]
        report["results"][index]["trajectory"]["actual_generation_call_indices"] = [
            2 - index
        ]
    assert not runner.report_automated_model_checks_passed(report)


def test_retrieval_error_rejects_verified_capture(scored_report):
    report = json.loads(scored_report)
    report["rag_protocol"]["name"] = "product_process_rag.v1"
    for row in report["results"]:
        row["rag_context"]["status"] = "retrieved"
    assert runner.report_automated_model_checks_passed(report)
    report["results"][0]["rag_context"]["status"] = "error"
    assert not runner.report_automated_model_checks_passed(report)


def test_candidate_reader_rejects_true_flags_with_no_evidence_and_failed_cleanup():
    report = {
        "schema_version": runner.REPORT_SCHEMA,
        "candidate_gate": {
            "passed": True,
            "fixed_twenty_complete": True,
            "post_format_repair_twenty_passed": True,
            "capture_verified": True,
            "semantic_review": {"status": "passed"},
        },
        "results": [],
        "engine_closed": False,
    }
    assert not runner.report_automated_model_checks_passed(report)
