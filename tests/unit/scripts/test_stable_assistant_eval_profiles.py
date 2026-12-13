"""Fixed comparison subsets reuse the product runner without changing old cases."""

import json

import pytest

from scripts.validation import run_stable_assistant_model_eval as runner
from XBrainLab.llm.tools import tool_catalog


@pytest.mark.parametrize(
    ("profile", "count"),
    [("core", 20), ("english", 6), ("recovery", 8), ("r3-comparison", 34)],
)
def test_profiles_have_fixed_unique_membership(profile, count):
    cases = runner.load_eval_profile(profile)
    assert len(cases) == len({case.case_id for case in cases}) == count
    if profile == "core":
        assert cases == runner.load_single_turn_cases()
    if profile == "r3-comparison":
        assert cases == (
            *runner.load_single_turn_cases(),
            *runner.load_eval_profile("english"),
            *runner.load_eval_profile("recovery"),
        )


def test_unknown_profile_does_not_fall_back_to_core():
    with pytest.raises(ValueError, match="profile"):
        runner.load_eval_profile("unknown")


@pytest.mark.parametrize("profile", ["english", "recovery"])
def test_comparison_manifest_corruption_fails_closed(profile, tmp_path, monkeypatch):
    name = "DEFAULT_ENGLISH_CASES" if profile == "english" else "DEFAULT_RECOVERY_CASES"
    changed = tmp_path / "changed.json"
    changed.write_bytes(getattr(runner, name).read_bytes() + b" ")
    monkeypatch.setattr(runner, name, changed)
    with pytest.raises(ValueError, match="manifest changed"):
        runner.load_eval_profile(profile)


def test_english_replies_score_only_tool_decision_and_never_host_rescue():
    cases = runner.load_eval_profile("english")
    registry = tool_catalog()
    for case in cases[2:]:
        # The approved scope excludes prose quality, including this poor answer.
        good = runner.evaluate_case_trajectory(
            case,
            registry,
            lambda _: '{"tool_name":"respond_to_user","parameters":{"message":"Done."}}',
        )
        assert good.raw_score.passed
        assert good.post_recovery_score.passed
        wrong = runner.evaluate_case_trajectory(
            case,
            registry,
            lambda _: '{"tool_name":"apply_notch_filter","parameters":{"freq":50}}',
        )
        assert not wrong.raw_score.passed
        assert not wrong.post_recovery_score.passed
        assert len(wrong.attempts) == 1


def test_recovery_cases_publish_expected_action_without_oracle_in_request():
    registry = tool_catalog()
    cases = runner.load_eval_profile("recovery")
    assert [case.case_id for case in cases] == [
        "TEST-A02-01-V0",
        "TEST-A02-01-V1",
        "TEST-A02-02-V1",
        "TEST-A03-01-V1",
        "TEST-A04-02-V1",
        "TEST-A12-02-V0",
        "TEST-A15-02-V0",
        "TEST-A15-02-V1",
    ]
    for case in cases:
        assembler, _ = runner._case_assembler(case, registry)
        messages, _ = runner._assemble_messages(case, assembler, None)
        assert assembler.latest_tool_publication.permits(case.expected_tool)
        assert case.user_input in messages[-1]["content"]
        assert "source_sha256" not in str(messages)
        assert "expected_tool" not in str(messages)
        response = json.dumps(
            {"tool_name": case.expected_tool, "parameters": case.expected_parameters}
        )
        assert runner.score_model_response(case, response, registry).passed


@pytest.mark.parametrize("bad_args", [["--strict"], ["--case-id", "clarify_notch_en"]])
def test_preview_rejects_scoring_or_unknown_case(bad_args):
    with pytest.raises(SystemExit) as failure:
        runner.main(["--preview-inputs", *bad_args])
    assert failure.value.code == 2


def test_preview_uses_the_selected_real_case_without_loading_model(
    tmp_path, monkeypatch
):
    from transformers import AutoTokenizer

    class Tokenizer:
        def encode(self, text, *, add_special_tokens):
            assert not add_special_tokens
            return text.split()

        def apply_chat_template(self, messages, *, tokenize, add_generation_prompt):
            assert add_generation_prompt
            text = json.dumps(messages)
            return text.split() if tokenize else text

    def tokenizer(model, **kwargs):
        assert model == runner.BOUNDED_BASELINE_MODEL_ID
        assert kwargs["revision"] == runner.BOUNDED_BASELINE_MODEL_REVISION
        assert kwargs["local_files_only"] and not kwargs["trust_remote_code"]
        return Tokenizer()

    monkeypatch.setattr(AutoTokenizer, "from_pretrained", tokenizer)
    monkeypatch.setattr(
        runner.LLMEngine, "load_model", lambda *_: pytest.fail("loaded")
    )
    output = tmp_path / "prompt.json"
    args = [
        "--preview-inputs",
        "--rag-mode",
        "off",
        "--case-id",
        "missing_bandpass_en",
        "--json-out",
        str(output),
    ]
    assert runner.main(args) == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    (row,) = report["inputs"]
    assert row["case_id"] == "missing_bandpass_en"
    assert row["max_input_tokens"] == 7680
    assert row["prefit_token_count"] == row["token_count"] > 0
    assert row["optional_context_dropped"] is False
    assert row["processed_messages"] == json.loads(row["final_prompt"])
    assert row["raw_messages"][-1] == row["processed_messages"][-1]
    assert report["experiment_identity"]["source_sha"]
    assert report["invocation"]["argv"] == args
    assert not runner.report_automated_model_checks_passed(report)


def test_cli_profiles_and_breadth_are_mutually_exclusive():
    with pytest.raises(SystemExit) as failure:
        runner.main(["--profile", "english", "--breadth"])
    assert failure.value.code == 2


@pytest.mark.parametrize(
    ("argv", "count"),
    [
        ([], 20),
        (["--breadth"], 74),
        (["--profile", "r3-comparison"], 34),
        (["--profile", "english"], 6),
        (["--profile", "recovery"], 8),
    ],
)
def test_cli_passes_the_selected_cases_to_existing_runner(
    argv, count, monkeypatch, capsys
):
    from XBrainLab.llm.core.config import LLMConfig

    monkeypatch.setattr(LLMConfig, "load_from_file", lambda: LLMConfig(device="cpu"))
    received = []

    def evaluate(_config, cases, **_kwargs):
        received.extend(cases)
        return {"case_summaries": {"total": {"complete": True}}}

    monkeypatch.setattr(runner, "run_eval", evaluate)
    assert runner.main(argv) == 0
    assert len(received) == count
    report = json.loads(capsys.readouterr().out)
    assert report["invocation"]["argv"] == argv


def test_comparison_report_identifies_actual_cases_without_certifying_core(monkeypatch):
    from XBrainLab.llm.core.config import LLMConfig

    class Engine:
        def __init__(self, _config):
            pass

        def load_model(self):
            pass

        def generate_stream(self, _messages, **_kwargs):
            yield '{"tool_name":"respond_to_user","parameters":{"message":"Done."}}'

        def close(self):
            return True

    monkeypatch.setattr(runner, "LLMEngine", Engine)
    cases = runner.load_eval_profile("english")
    report = runner.run_eval(LLMConfig(device="cpu"), cases, rag_mode="off")
    assert report["case_set_identity"]["case_ids"] == [case.case_id for case in cases]
    assert report["case_set_identity"]["case_count"] == 6
    assert len(report["case_set_identity"]["cases_sha256"]) == 64
    assert not report["candidate_gate"]["fixed_twenty_complete"]
    assert report["case_summaries"]["total"]["post_recovery_passed"] == 4
    assert all(
        row["score_scope"].startswith("tool_decision_only") for row in report["results"]
    )
