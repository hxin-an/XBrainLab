"""Resource-admission regressions for local Granite model materialization."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from XBrainLab.backend.application.errors import (
    PreconditionError,
)
from XBrainLab.backend.application.resource_guard import (
    ResourceChecker,
)
from XBrainLab.llm.core.backends.local import LocalBackend
from XBrainLab.llm.core.config import LLMConfig
from XBrainLab.llm.core.model_catalog import (
    BYTES_PER_GB,
    PRIMARY_LOCAL_MODEL_ID,
    local_model_spec,
)


def _memory(available):
    return {
        "available_bytes": available,
        "total_bytes": None if available is None else available * 2,
        "used_bytes": available,
    }


@pytest.mark.parametrize(
    "available,acknowledged,risk",
    [
        (BYTES_PER_GB, False, "blocking"),
        (20 * BYTES_PER_GB, False, "safe"),
        (None, False, "unknown"),
        (None, True, "unknown"),
        (10 * BYTES_PER_GB, True, "warning"),
    ],
)
def test_every_cpu_activation_checks_memory_before_materialization(
    materialization, available, acknowledged, risk
):
    config = LLMConfig(device="cpu", local_runtime_notice_acknowledged=acknowledged)
    assert config.model_name == PRIMARY_LOCAL_MODEL_ID
    attempts = 2 if risk == "warning" else 1
    with patch.object(
        ResourceChecker, "get_system_ram_status", return_value=_memory(available)
    ) as query:
        for _ in range(attempts):
            backend = LocalBackend(config)
            if risk == "safe":
                backend.load()
                assert backend.is_loaded is True
                assert [kind for kind, *_ in materialization.loads] == [
                    "tokenizer",
                    "model",
                ]
                continue

            with pytest.raises(PreconditionError) as raised:
                backend.load()

            error = raised.value
            assert error.recoverable is True
            preflight = error.diagnostics["resource_preflight"]
            assert preflight["risk_level"] == risk
            if risk != "blocking":
                assert (
                    error.diagnostics["code"]
                    == "local_model_load_resource_risk_unconfirmed"
                )
                assert error.diagnostics["retryable"] is True
                assert preflight["requires_confirmation"] is True
                assert "Retry" in error.message
            assert not materialization.loads
            assert backend.is_loaded is False
    assert query.call_count == attempts


@pytest.mark.parametrize(
    "device,available_gb,oom", [(1, 1, False), (2, 20, False), (0, 20, True)]
)
def test_cuda_admission_and_partial_load_cleanup(
    materialization, device, available_gb, oom, monkeypatch
):
    config = LLMConfig(
        device=f"cuda:{device}", local_runtime_notice_acknowledged=device != 2
    )
    backend = LocalBackend(config)
    queries = []

    def gpu_status(gpu_index=None):
        queries.append(gpu_index)
        return {
            **_memory(available_gb * BYTES_PER_GB),
            "gpu_name": "Test GPU",
            "allocated_bytes": 0,
            "reserved_bytes": 0,
            "gpu_index": gpu_index,
            "device_count": 4,
            "reason": None,
            "query_error_type": None,
        }

    monkeypatch.setattr(
        ResourceChecker, "get_gpu_vram_status", staticmethod(gpu_status)
    )
    model = materialization.model
    if oom:
        model.to.side_effect = RuntimeError("CUDA out of memory")
    elif available_gb == 20:
        backend.load()
        assert queries == [device]
        materialization.probe.assert_called_once_with(1, device=config.device)
        model.to.assert_called_once_with(config.device)
        return

    with (
        patch("XBrainLab.llm.core.backends.local.release_cuda_cache") as release_cache,
        patch("XBrainLab.llm.core.backends.local.gc.collect") as collect,
        pytest.raises(PreconditionError) as raised,
    ):
        backend.load()

    assert queries == [device]
    assert backend.is_loaded is False
    if not oom:
        assert "resource_preflight" in raised.value.diagnostics
        assert "code" not in raised.value.diagnostics
        release_cache.assert_not_called()
        assert not materialization.loads
        return

    assert raised.value.recoverable is True
    assert raised.value.diagnostics["code"] == "local_model_load_cuda_oom"
    assert "GPU memory" in raised.value.message
    assert [kind for kind, *_ in materialization.loads] == ["tokenizer", "model"]
    assert backend.model is None
    assert backend.tokenizer is None
    collect.assert_called_once()
    release_cache.assert_called_once()


def test_catalog_estimate_drives_selected_device_admission() -> None:
    spec = local_model_spec(PRIMARY_LOCAL_MODEL_ID)

    assert spec is not None
    assert spec.estimated_vram_gb * BYTES_PER_GB == 8 * BYTES_PER_GB
