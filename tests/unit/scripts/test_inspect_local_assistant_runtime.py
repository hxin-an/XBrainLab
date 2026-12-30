from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from unittest.mock import create_autospec, patch

import pytest

from scripts.dev.sensitive_path_redaction import contains_sensitive_path
from scripts.validation.inspect_local_assistant_runtime import (
    classify_runtime,
    main,
    run_prompt_smoke,
    run_structured_output_smoke,
)
from tests.model_cache import create_hf_cache
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.engine import LLMEngine
from XBrainLab.llm.core.generation import GenerationProfile


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    config = LLMConfig(device="cpu", cache_dir=str(tmp_path / "models"))
    monkeypatch.setattr(config, "missing_local_runtime_packages", list)
    return config


def test_classify_runtime_reports_cpu_fallback(runtime, monkeypatch):
    runtime.device = "cuda"
    runtime.load_in_4bit = True
    create_hf_cache(Path(runtime.cache_dir), runtime.model_name, monkeypatch)
    with patch.object(
        runtime, "local_backend_cpu_fallback_reason", return_value="no kernel image"
    ) as probe:
        result = classify_runtime(runtime)

    probe.assert_called_once_with()
    assert result["classification"] == "cpu-fallback"
    assert result["has_local_cache"] is True
    assert result["effective_load_in_4bit"] is False
    assert result["gpu_fallback_reason"] == "no kernel image"


def test_classify_runtime_reports_missing_cache(runtime):
    result = classify_runtime(runtime)
    assert result["classification"] == "missing-cache"
    assert result["has_local_cache"] is False


def test_runtime_cli_outputs_redacted_cache_identity(
    tmp_path: Path,
    capsys,
) -> None:
    config = LLMConfig()
    config.cache_dir = str(tmp_path / "private-model-cache")

    with patch.object(LLMConfig, "load_from_file", return_value=config):
        exit_code = main([])

    output = capsys.readouterr().out
    payload = json.loads(output)
    assert exit_code == 0
    assert {
        "classification",
        "current_backend_mode",
        "inspected_backend_mode",
        "primary_local_model",
    } <= payload.keys()
    assert config.cache_dir not in output
    assert "cache_dir" not in payload
    assert payload["cache_identity"]["redacted"] is True
    assert payload["cache_identity"]["path_sha256"]


@pytest.mark.parametrize(
    "cache_alias",
    [
        "/mnt/d/XBrainLabCache/models",
        "D:/XBrainLabCache/models",
        "D:\\XBrainLabCache\\models",
        json.dumps("D:\\XBrainLabCache\\models")[1:-1],
        "\\\\wsl.localhost\\Ubuntu\\mnt\\d\\XBrainLabCache\\models",
        "\\\\wsl$\\Ubuntu\\mnt\\d\\XBrainLabCache\\models",
    ],
    ids=("wsl", "windows-slash", "windows", "json", "unc-localhost", "unc-dollar"),
)
def test_runtime_cli_redacts_cache_aliases_from_nested_diagnostics(
    cache_alias: str,
    capsys,
) -> None:
    canonical = "/mnt/d/XBrainLabCache/models"
    config = LLMConfig(cache_dir=canonical)
    classified = {
        "cache_dir": canonical,
        "cache_candidates": [],
        "disallowed_cache_candidates": [],
        "classification": "missing-cache",
        "message": f"Cache unavailable at {cache_alias}",
        "details": {"error": cache_alias},
    }

    with (
        patch.object(LLMConfig, "load_from_file", return_value=config),
        patch(
            "scripts.validation.inspect_local_assistant_runtime.classify_runtime",
            return_value=classified,
        ),
    ):
        exit_code = main(["--format", "json"])

    output = capsys.readouterr().out
    assert exit_code == 0
    assert (
        contains_sensitive_path(
            output,
            {canonical: "<redacted:model-cache>"},
        )
        is False
    )
    assert output.count("<redacted:model-cache>") >= 2


@pytest.mark.parametrize("run_smoke", [run_prompt_smoke, run_structured_output_smoke])
def test_smoke_skips_when_local_runtime_unavailable(tmp_path: Path, run_smoke):
    config = LLMConfig()
    config.cache_dir = str(tmp_path / "models")

    result = run_smoke(config)

    assert result["status"] == "skipped"
    assert "Local runtime unavailable" in result["message"]


@pytest.fixture
def engine_type(runtime, monkeypatch):
    create_hf_cache(Path(runtime.cache_dir), runtime.model_name, monkeypatch)
    with patch(
        "scripts.validation.inspect_local_assistant_runtime.LLMEngine"
    ) as engine:
        yield engine


def _separate_engines(engine_type, streams):
    engines = []
    for stream in streams:
        engine = create_autospec(LLMEngine, instance=True)
        engine.generate_stream.return_value = stream
        engines.append(engine)
    engine_type.side_effect = engines
    return engines


def _proposal(action="switch_panel", parameters=None, **extra):
    values = {"panel_name": "dataset"} if parameters is None else parameters
    return json.dumps({"tool_name": action, "parameters": values, **extra})


def test_smokes_use_independent_budgets_and_close_both_engines(engine_type, runtime):
    config = runtime
    prompt_engine, structured_engine = _separate_engines(
        engine_type, [iter(["READY"]), iter([_proposal()])]
    )
    prompt = run_prompt_smoke(config, prompt="Ready?")
    assert prompt["status"] == "passed"
    assert prompt["response"] == "READY"
    prompt_engine.close.assert_called_once_with()
    assert run_structured_output_smoke(config)["status"] == "passed"
    for engine in (prompt_engine, structured_engine):
        engine.close.assert_called_once_with()
    configs = [call.args[0] for call in engine_type.call_args_list]
    assert [item.max_new_tokens for item in configs] == [32, 256]
    assert all(not item.do_sample for item in configs)
    assert config.max_new_tokens == 512
    assert config.do_sample
    [first] = prompt_engine.generate_stream.call_args_list
    [second] = structured_engine.generate_stream.call_args_list
    assert first.args[0][-1]["content"] == "Ready?"
    assert first.kwargs["profile"] is GenerationProfile.INFORMATIONAL_TEXT
    assert second.kwargs["profile"] is GenerationProfile.STRUCTURED_DECISION
    assert _proposal() in second.args[0][-1]["content"]


def test_structured_smoke_closes_engine_when_generation_fails(engine_type, runtime):
    engine_type.return_value.generate_stream.side_effect = RuntimeError("failed")
    result = run_structured_output_smoke(runtime)
    assert result["status"] == "failed"
    engine_type.return_value.close.assert_called_once_with()


@pytest.mark.parametrize(
    ("response", "failure"),
    [
        (_proposal("query_state", {}), "target_contract"),
        (_proposal(workflow_stage="unavailable"), "output_format"),
        (_proposal(parameters={"panel_name": "dashboard"}), "target_contract"),
        (
            _proposal(parameters={"panel_name": "dataset", "extra": True}),
            "target_contract",
        ),
        (_proposal(mode="continue"), "output_format"),
        ('{"tool_name":"get_state","arguments":{}}', "output_format"),
        ("Here is the action:\n```json\n" + _proposal() + "\n```", "output_format"),
    ],
)
def test_structured_smoke_rejects_non_target_tool_call(
    engine_type, runtime, response, failure
):
    engine_type.return_value.generate_stream.return_value = iter([response])
    result = run_structured_output_smoke(runtime)
    assert result["status"] == "failed"
    assert result["failure_type"] == failure
    engine_type.return_value.close.assert_called_once_with()


@pytest.mark.parametrize(
    ("options", "replies", "expected", "exit_code"),
    [
        (["--prompt-smoke"], ["READY"], {"prompt_smoke": "passed"}, 0),
        (["--structured-smoke"], ["bad"], {"structured_output_smoke": "failed"}, 1),
        (
            ["--prompt-smoke", "--structured-smoke"],
            ["", _proposal()],
            {"prompt_smoke": "failed", "structured_output_smoke": "passed"},
            1,
        ),
    ],
)
def test_strict_cli_runs_requested_smokes_without_polluting_json(
    runtime, engine_type, capsys, options, replies, expected, exit_code
):
    logger = logging.getLogger("XBrainLab.LLM")
    handler = logging.StreamHandler(sys.stdout)
    logger.addHandler(handler)
    original_level = logger.level
    logger.setLevel(logging.INFO)

    def generate(reply):
        logger.info("runtime detail that must not corrupt JSON")
        yield reply

    engines = _separate_engines(engine_type, map(generate, replies))
    try:
        with patch.object(LLMConfig, "load_from_file", return_value=runtime):
            status = main(["--format", "json", *options, "--strict"])
    finally:
        logger.removeHandler(handler)
        logger.setLevel(original_level)

    assert status == exit_code
    result = json.loads(capsys.readouterr().out)
    assert {
        key: row["status"] for key, row in result.items() if key.endswith("_smoke")
    } == expected
    for engine in engines:
        engine.close.assert_called_once_with()
