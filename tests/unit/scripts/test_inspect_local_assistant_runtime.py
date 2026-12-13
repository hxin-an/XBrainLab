from __future__ import annotations

import json
import logging
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.dev.sensitive_path_redaction import contains_sensitive_path
from scripts.validation.inspect_local_assistant_runtime import (
    classify_runtime,
    main,
    render_markdown,
    run_prompt_smoke,
    run_structured_output_smoke,
)
from tests.model_cache import create_hf_cache
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.generation import GenerationProfile


def test_classify_runtime_reports_cpu_fallback(tmp_path: Path, monkeypatch):
    config = LLMConfig()
    config.device = "cuda"
    config.cache_dir = str(tmp_path / "models")
    config.load_in_4bit = True
    create_hf_cache(Path(config.cache_dir), config.model_name, monkeypatch)

    with (
        patch(
            "XBrainLab.llm.core.config.importlib.util.find_spec",
            return_value=object(),
        ),
        patch.object(
            LLMConfig,
            "local_backend_cpu_fallback_reason",
            return_value="no kernel image",
        ) as probe,
    ):
        result = classify_runtime(config)

    probe.assert_called_once_with()
    assert result["classification"] == "cpu-fallback"
    assert result["has_local_cache"] is True
    assert result["effective_load_in_4bit"] is False
    assert result["gpu_fallback_reason"] == "no kernel image"


def test_classify_runtime_reports_missing_cache(tmp_path: Path):
    config = LLMConfig()
    config.device = "cpu"
    config.cache_dir = str(tmp_path / "models")
    config.load_in_4bit = False

    with patch(
        "XBrainLab.llm.core.config.importlib.util.find_spec",
        return_value=object(),
    ):
        result = classify_runtime(config)

    assert result["classification"] == "missing-cache"
    assert result["has_local_cache"] is False


def test_render_markdown_includes_classification(tmp_path: Path):
    config = LLMConfig()
    config.inference_mode = "gemini"
    config.active_mode = "gemini"

    result = classify_runtime(config)
    rendered = render_markdown(result)

    assert "classification" in rendered
    assert "current backend mode" in rendered
    assert "inspected backend mode" in rendered
    assert "primary local model" in rendered


def test_runtime_cli_outputs_redacted_cache_identity(
    tmp_path: Path,
    capsys,
) -> None:
    config = LLMConfig()
    config.cache_dir = str(tmp_path / "private-model-cache")

    with patch.object(LLMConfig, "load_from_file", return_value=config):
        exit_code = main(["--format", "json"])

    output = capsys.readouterr().out
    payload = json.loads(output)
    assert exit_code == 0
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


def test_runtime_markdown_does_not_expose_cache_path(tmp_path: Path) -> None:
    config = LLMConfig()
    config.cache_dir = str(tmp_path / "private-model-cache")

    rendered = render_markdown(classify_runtime(config))

    assert config.cache_dir not in rendered
    assert "cache identity" in rendered


@pytest.mark.parametrize("run_smoke", [run_prompt_smoke, run_structured_output_smoke])
def test_smoke_skips_when_local_runtime_unavailable(tmp_path: Path, run_smoke):
    config = LLMConfig()
    config.cache_dir = str(tmp_path / "models")

    result = run_smoke(config)

    assert result["status"] == "skipped"
    assert "Local runtime unavailable" in result["message"]


@pytest.fixture
def engine_type():
    with (
        patch.object(LLMConfig, "has_local_model_cache", return_value=True),
        patch.object(LLMConfig, "missing_local_runtime_packages", return_value=[]),
        patch("scripts.validation.inspect_local_assistant_runtime.LLMEngine") as engine,
    ):
        yield engine


def _proposal(action="switch_panel", parameters=None, **extra):
    values = {"panel_name": "dataset"} if parameters is None else parameters
    return json.dumps({"tool_name": action, "parameters": values, **extra})


def test_smokes_use_independent_budgets_and_close_both_engines(engine_type):
    config = LLMConfig(device="cpu", max_new_tokens=512)
    engine = engine_type.return_value
    engine.generate_stream.side_effect = [iter(["READY"]), iter([_proposal()])]
    prompt = run_prompt_smoke(config, prompt="Ready?")
    assert prompt["status"] == "passed"
    assert prompt["response"] == "READY"
    engine.close.assert_called_once_with()
    assert run_structured_output_smoke(config)["status"] == "passed"
    assert engine.close.call_count == 2
    configs = [call.args[0] for call in engine_type.call_args_list]
    assert [item.max_new_tokens for item in configs] == [32, 256]
    assert all(not item.do_sample for item in configs)
    assert config.max_new_tokens == 512
    assert config.do_sample
    first, second = engine.generate_stream.call_args_list
    assert first.args[0][-1]["content"] == "Ready?"
    assert first.kwargs["profile"] is GenerationProfile.INFORMATIONAL_TEXT
    assert second.kwargs["profile"] is GenerationProfile.STRUCTURED_DECISION
    assert _proposal() in second.args[0][-1]["content"]


def test_structured_smoke_closes_engine_when_generation_fails(engine_type):
    engine_type.return_value.generate_stream.side_effect = RuntimeError("failed")
    result = run_structured_output_smoke(LLMConfig(device="cpu"))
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
def test_structured_smoke_rejects_non_target_tool_call(engine_type, response, failure):
    engine_type.return_value.generate_stream.return_value = iter([response])
    result = run_structured_output_smoke(LLMConfig(device="cpu"))
    assert result["status"] == "failed"
    assert result["failure_type"] == failure
    engine_type.return_value.close.assert_called_once_with()


def test_json_main_suppresses_product_info_logs(capsys):
    config = LLMConfig()
    runtime = {"classification": "gpu-ready"}
    logger = logging.getLogger("XBrainLab.LLM")
    handler = logging.StreamHandler(sys.stdout)
    logger.addHandler(handler)
    original_level = logger.level
    logger.setLevel(logging.INFO)

    def _prompt_smoke(_config):
        logger.info("runtime detail that must not corrupt JSON")
        return {"status": "passed", "message": "ok", "response": "READY"}

    try:
        with (
            patch.object(LLMConfig, "load_from_file", return_value=config),
            patch(
                "scripts.validation.inspect_local_assistant_runtime.classify_runtime",
                return_value=runtime,
            ),
            patch(
                "scripts.validation.inspect_local_assistant_runtime.run_prompt_smoke",
                side_effect=_prompt_smoke,
            ),
        ):
            exit_code = main(["--format", "json", "--prompt-smoke", "--strict"])
    finally:
        logger.removeHandler(handler)
        logger.setLevel(original_level)

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out)["prompt_smoke"]["status"] == "passed"


def test_strict_main_fails_when_requested_smoke_fails(capsys):
    config = LLMConfig()

    with (
        patch.object(LLMConfig, "load_from_file", return_value=config),
        patch(
            "scripts.validation.inspect_local_assistant_runtime.classify_runtime",
            return_value={"classification": "gpu-ready"},
        ),
        patch(
            "scripts.validation.inspect_local_assistant_runtime.run_structured_output_smoke",
            return_value={"status": "failed", "message": "bad", "response": ""},
        ),
    ):
        exit_code = main(["--format", "json", "--structured-smoke", "--strict"])

    assert exit_code == 1
    assert (
        json.loads(capsys.readouterr().out)["structured_output_smoke"]["status"]
        == "failed"
    )
