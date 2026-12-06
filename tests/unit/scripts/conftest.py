"""Fixtures for exercising the command-line development tools."""

from pathlib import Path

import pytest


@pytest.fixture
def child_test_project(tmp_path: Path) -> Path:
    """Give generated child tests their own collection root, including across drives."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    return tmp_path
