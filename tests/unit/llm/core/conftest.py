"""Scoped fixtures for local-runtime and downloader process contracts."""

from __future__ import annotations

import os

import pytest

from XBrainLab.backend.application.resource_guard import ResourceChecker


@pytest.fixture(autouse=True)
def keep_spawned_children_outside_pytest_cov(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep real child startup observable instead of instrumenting the child."""
    for name in tuple(os.environ):
        if name.startswith("COV_CORE_"):
            monkeypatch.delenv(name, raising=False)


@pytest.fixture
def safe_cpu_model_load_ram(monkeypatch):
    """Keep mocked model materialization independent of host memory pressure."""
    monkeypatch.setattr(
        ResourceChecker,
        "get_system_ram_status",
        staticmethod(
            lambda: {
                "total_bytes": 64 * 1024**3,
                "available_bytes": 48 * 1024**3,
                "used_bytes": 16 * 1024**3,
            }
        ),
    )


@pytest.fixture
def materialization(monkeypatch, safe_cpu_model_load_ram):
    """Exercise model loading without allocating GPU memory or reading weights."""
    from types import SimpleNamespace
    from unittest.mock import Mock

    import torch
    import transformers

    model = Mock(spec=["to"])
    tokenizer = object()
    loads = []

    def load(kind, result):
        def from_pretrained(model_id, **options):
            loads.append((kind, model_id, options))
            return result

        return from_pretrained

    probe = Mock(return_value=object())
    quantization = Mock()
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(torch, "zeros", probe)
    monkeypatch.setattr(transformers, "BitsAndBytesConfig", quantization)
    monkeypatch.setattr(
        transformers.AutoTokenizer, "from_pretrained", load("tokenizer", tokenizer)
    )
    monkeypatch.setattr(
        transformers.AutoModelForCausalLM, "from_pretrained", load("model", model)
    )
    return SimpleNamespace(
        loads=loads,
        model=model,
        tokenizer=tokenizer,
        probe=probe,
        quantization=quantization,
    )
