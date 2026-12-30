from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts.validation import run_native_platform_product_smoke as smoke
from scripts.validation.run_native_platform_product_smoke import (
    REQUIRED_ISOLATED_ENV,
    build_isolated_environment,
)


class _Startup:
    """Inject the child lifecycle but exercise the actual timeout cleanup."""

    returncode = 0
    timeout = False
    signalled = False
    output = (
        "MainWindow initialized\n"
        "XBrainLab startup smoke platform: windows\n"
        "XBrainLab startup smoke close requested\n"
    )

    def communicate(self, timeout):
        if self.signalled:
            assert timeout == smoke.TERMINATION_GRACE_SECONDS
        else:
            assert timeout == smoke.TIMEOUT_SECONDS
            if self.timeout:
                raise subprocess.TimeoutExpired(("python", "run.py"), timeout)
        return self.output, ""


class _Owner:
    closed = False
    quiescent = True

    def __init__(self):
        self.child = _Startup()

    def signal(self, *, force):
        assert self.child.timeout and not force
        self.child.signalled = True

    def wait_for_exit(self, timeout_seconds: float) -> bool:
        assert timeout_seconds == smoke.QUIESCENCE_GRACE_SECONDS
        return self.quiescent

    def close(self, *, grace_seconds: float) -> None:
        assert grace_seconds == smoke.TERMINATION_GRACE_SECONDS
        self.closed = True


@pytest.fixture
def startup(monkeypatch):
    owner = _Owner()
    captured_environment: dict[str, str] = {}

    def spawn(*_args, **kwargs):
        captured_environment.update(kwargs["env"])
        return owner.child, owner

    monkeypatch.setattr(smoke, "spawn_owned_process", spawn)
    return owner, captured_environment


@pytest.mark.parametrize("initialized", [True, False])
def test_startup_smoke_rejects_app_that_remains_running(startup, initialized):
    owner, _ = startup
    child = owner.child
    child.timeout = True
    if not initialized:
        child.output = "still loading\n"

    result = smoke.run_startup_smoke(
        expected_platform="windows" if initialized else None
    )

    assert result["passed"] is False
    assert result["timed_out"] is True
    assert result["return_code"] == 124
    assert result["saw_main_window_initialized"] is initialized
    assert result["saw_close_requested"] is initialized
    assert result["qt_platform"] == ("windows" if initialized else "")
    assert result["process_tree_quiescent"] is False
    assert child.signalled and owner.closed


def test_startup_smoke_accepts_clean_native_close(startup) -> None:
    owner, captured_environment = startup
    result = smoke.run_startup_smoke(expected_platform="windows")

    assert result["passed"] is True
    assert result["timed_out"] is False
    assert result["return_code"] == 0
    assert result["qt_platform"] == "windows"
    assert result["saw_close_requested"] is True
    assert result["process_tree_quiescent"] is True
    assert captured_environment["XBRAINLAB_STARTUP_SMOKE_CLOSE_MS"] == "1000"
    isolated_root = Path(str(result["isolated_root"]))
    assert " " in isolated_root.name
    assert any(ord(character) > 127 for character in isolated_root.name)
    isolated_environment = result["isolated_environment"]
    assert isinstance(isolated_environment, dict)
    assert set(isolated_environment) == set(REQUIRED_ISOLATED_ENV)
    for name, path in isolated_environment.items():
        assert captured_environment[name] == path
        Path(path).relative_to(isolated_root)
    assert not isolated_root.exists()
    assert owner.closed is True


@pytest.mark.parametrize(
    ("platform", "quiescent"), [("cocoa", True), ("windows", False)]
)
def test_startup_smoke_requires_platform_and_child_exit(startup, platform, quiescent):
    owner, _ = startup
    owner.quiescent = quiescent
    result = smoke.run_startup_smoke(expected_platform=platform)
    assert result["passed"] is False
    assert result["qt_platform"] == "windows"
    assert result["timed_out"] is False
    assert result["return_code"] == 0
    assert result["process_tree_quiescent"] is quiescent
    assert owner.closed is True


def test_startup_smoke_preserves_explicit_ci_isolation(
    monkeypatch, tmp_path, startup
) -> None:
    owner, captured_environment = startup
    isolated_root = tmp_path / "Native 測試"
    isolated_environment = build_isolated_environment(isolated_root)
    for name, value in isolated_environment.items():
        monkeypatch.setenv(name, value)
    result = smoke.run_startup_smoke(
        expected_platform="windows",
        expected_isolated_root=isolated_root,
    )

    assert result["passed"] is True
    assert result["isolated_root"] == str(isolated_root.resolve())
    assert result["isolated_environment"] == isolated_environment
    assert isolated_root.exists()
    for name, value in isolated_environment.items():
        assert captured_environment[name] == value
    assert owner.closed is True
