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
