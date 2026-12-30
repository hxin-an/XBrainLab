"""Behavior tests for the single assistant runtime selection owner."""

from __future__ import annotations

from dataclasses import FrozenInstanceError, replace

import pytest

from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.runtime_selection import (
    AssistantRuntimeBackend,
    AssistantRuntimeLaunchResolver,
    AssistantRuntimeSelectionFailureCode,
    AssistantRuntimeSelectionOutcome,
)


def _runtime_config(
    monkeypatch: pytest.MonkeyPatch,
    *,
    model_id: str | None = None,
    ready_models: set[str] | None = None,
) -> LLMConfig:
    config = LLMConfig(
        model_name=model_id or LLMConfig.default_local_model_id(),
    )
    ready = ready_models or {config.model_name}
    monkeypatch.setattr(
        config,
        "has_local_model_cache",
        lambda candidate=None: (candidate or config.model_name) in ready,
    )
    monkeypatch.setattr(config, "missing_local_runtime_packages", list)
    monkeypatch.setattr(config, "local_backend_cpu_fallback_reason", lambda: None)
    return config


def test_resolver_freezes_the_exact_launch_selection_and_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary = LLMConfig.default_local_model_id()
    config = _runtime_config(monkeypatch, model_id=primary)
    config.temperature = 0.25

    resolution = AssistantRuntimeLaunchResolver().resolve(config)

    assert resolution.available is True
    assert resolution.failure is None
    spec = resolution.launch_spec
    assert spec is not None
    assert spec.backend is AssistantRuntimeBackend.LOCAL
    assert spec.requested_model_id == primary
    assert spec.model_id == primary
    assert spec.outcome is AssistantRuntimeSelectionOutcome.EXACT
    assert spec.activation_id == 0
    for invalid in (True, -1, "1"):
        with pytest.raises(ValueError, match="activation id"):
            replace(spec, activation_id=invalid)

    config.model_name = "microsoft/Phi-4-mini-instruct"
    config.temperature = 1.75

    launch_config = spec.build_config()
    assert launch_config.model_name == primary
    assert launch_config.temperature == 0.25
    with pytest.raises(FrozenInstanceError):
        setattr(  # noqa: B010 - exercise frozen guard.
            spec,
            "model_id",
            "microsoft/Phi-4-mini-instruct",
        )


@pytest.mark.parametrize(
    "model_id",
    [
        "ibm-granite/granite-4.0-micro",
        "ibm-granite/granite-3.3-2b-instruct",
    ],
)
def test_resolver_accepts_each_catalog_model_exactly_without_fallback(
    monkeypatch: pytest.MonkeyPatch,
    model_id: str,
) -> None:
    config = _runtime_config(monkeypatch, model_id=model_id)

    resolution = AssistantRuntimeLaunchResolver().resolve(config)

    assert resolution.launch_spec is not None
    assert resolution.launch_spec.requested_model_id == model_id
    assert resolution.launch_spec.model_id == model_id
    assert resolution.launch_spec.outcome is AssistantRuntimeSelectionOutcome.EXACT


def test_resolver_makes_cuda_to_cpu_fallback_explicit_before_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _runtime_config(monkeypatch)
    config.device = "cuda:0"
    config.load_in_4bit = True
    monkeypatch.setattr(
        config,
        "local_backend_cpu_fallback_reason",
        lambda: "CUDA is not available",
    )

    resolution = AssistantRuntimeLaunchResolver().resolve(config)

    assert resolution.launch_spec is not None
    spec = resolution.launch_spec
    assert spec.settings.device == "cpu"
    assert spec.settings.load_in_4bit is False
    assert spec.execution_device == "cpu"
    assert spec.device_fallback_reason == "CUDA is not available"
    assert config.device == "cuda:0"
    assert config.load_in_4bit is True


def test_persisted_first_run_notice_is_not_copied_into_engine_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _runtime_config(monkeypatch)
    config.local_runtime_notice_acknowledged = True

    resolution = AssistantRuntimeLaunchResolver().resolve(config)

    assert resolution.launch_spec is not None
    launch_config = resolution.launch_spec.build_config()
    assert config.local_runtime_notice_acknowledged is True
    assert launch_config.local_runtime_notice_acknowledged is False
    assert not hasattr(
        resolution.launch_spec.settings,
        "local_runtime_notice_acknowledged",
    )


@pytest.mark.parametrize(
    "kind,identifier,code",
    [
        (
            "missing",
            LLMConfig.default_local_model_id(),
            AssistantRuntimeSelectionFailureCode.RUNTIME_UNAVAILABLE,
        ),
        ("disabled", None, AssistantRuntimeSelectionFailureCode.RUNTIME_DISABLED),
        *(
            ("backend", name, AssistantRuntimeSelectionFailureCode.UNKNOWN_BACKEND)
            for name in ("", "gemini", "unknown-runtime")
        ),
        *(
            ("model", name, AssistantRuntimeSelectionFailureCode.UNKNOWN_MODEL)
            for name in ("", "gpt-4o", "unknown/model")
        ),
        *(
            ("retired", name, AssistantRuntimeSelectionFailureCode.UNKNOWN_MODEL)
            for name in (
                "microsoft/Phi-4-mini-instruct",
                "microsoft/Phi-3.5-mini-instruct",
            )
        ),
    ],
)
def test_unavailable_runtime_never_falls_back(monkeypatch, kind, identifier, code):
    config = _runtime_config(
        monkeypatch, model_id=identifier if kind == "retired" else None
    )
    unsupported = "unsupported/cache-only-model"
    checked = []

    def cached(candidate=None):
        checked.append(candidate)
        return kind != "missing" or candidate == unsupported

    monkeypatch.setattr(config, "has_local_model_cache", cached)
    config.local_model_enabled = kind != "disabled"
    overrides = (
        {f"requested_{kind}_id": identifier} if kind in ("backend", "model") else {}
    )
    result = AssistantRuntimeLaunchResolver().resolve(config, **overrides)
    assert not result.available and result.launch_spec is None
    failure = result.failure
    assert failure is not None and failure.code is code
    if kind == "backend":
        assert failure.requested_backend_id == identifier
    elif kind != "disabled":
        assert failure.requested_model_id == identifier
    if kind == "retired":
        assert "no longer available" in failure.message
        assert LLMConfig.default_local_model_id() in failure.message
    if kind == "missing":
        assert identifier in failure.message and unsupported not in failure.message
    assert checked == ([identifier] if kind == "missing" else [])
