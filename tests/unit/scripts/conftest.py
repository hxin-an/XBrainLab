"""Fixtures for exercising the command-line development tools."""

import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest


@pytest.fixture
def child_test_project(tmp_path: Path) -> Path:
    """Give generated child tests their own collection root, including across drives."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    return tmp_path


@pytest.fixture
def moabb_disk(monkeypatch):
    """Keep the real resource plan independent of free space on the checkout drive."""
    from scripts.validation.moabb_user_journeys import storage

    usage = SimpleNamespace(free=4 * 1024**3)
    monkeypatch.setattr(storage, "shutil", SimpleNamespace(disk_usage=lambda _: usage))
    return usage


@pytest.fixture
def recording_replaced_on_read(tmp_path, monkeypatch):
    def make_fixture(read_number=2, replacement=b"other"):
        original = b"first"
        cached = tmp_path / "recording.edf"
        cached.write_bytes(original)
        newer = tmp_path / "replacement.edf"
        newer.write_bytes(replacement)
        open_path = Path.open
        reads = 0

        def open_recording(path, mode="r", *args, **kwargs):
            nonlocal reads
            if path == cached and mode == "rb":
                reads += 1
                if reads == read_number:
                    newer.replace(cached)
            return open_path(path, mode, *args, **kwargs)

        monkeypatch.setattr(Path, "open", open_recording)
        return cached, original, replacement

    return make_fixture


@pytest.fixture
def isolated_handoff_git_environment(monkeypatch):
    """Synthetic handoff repositories must never use the caller's index or worktree."""
    for name in tuple(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)


@pytest.fixture
def public_runner_rows(monkeypatch):
    """Isolate CPU training for tests of aggregation and the on-disk CI reader."""
    from scripts.validation import run_public_cross_source_training_smoke as smoke

    rows = {}
    for fixture in (*smoke.PUBLIC_TRAINING_FIXTURES, *smoke.PUBLIC_EPOCH_ONLY_FIXTURES):
        name = fixture["name"]
        protocol = smoke.REQUIRED_PUBLIC_SMOKE_PROTOCOLS[name]
        rows[name] = smoke.SmokeResult(
            name=name,
            filename=fixture["filename"],
            source_family=fixture["source_family"],
            protocol=protocol,
            status="passed",
            message="ok",
            dataset_count=int(protocol == "training"),
            artifacts_reloaded=protocol == "training",
        )

    monkeypatch.setattr(
        smoke, "run_fixture_smoke", lambda fixture, repo_root: rows[fixture["name"]]
    )
    return rows


@pytest.fixture
def restore_capture_application_style(qapp):
    """Keep the capture CLI's Fusion choice out of neighboring widget tests."""
    previous_style = qapp.style().objectName()
    try:
        yield
    finally:
        assert qapp.setStyle(previous_style) is not None
        assert qapp.style().objectName() == previous_style


@pytest.fixture(scope="module")
def offscreen_capture():
    """Run one real capture per test module, keeping the PNGs until its last test."""
    with TemporaryDirectory(prefix="xbl-qt-") as folder:
        output = Path(folder)

        def run(script, *, training=False):
            extra = (
                ["--training-output-dir", str(output / "training")] if training else []
            )
            result = subprocess.run(  # noqa: S603 - fixed repository entry point
                [sys.executable, script.__file__, "--output-dir", folder, *extra],
                env={
                    **os.environ,
                    "QT_QPA_PLATFORM": "offscreen",
                    "CUDA_VISIBLE_DEVICES": "-1",
                    "MNE_DONTWRITE_HOME": "true",
                },
                cwd=script.ROOT,
                timeout=180,
                capture_output=True,
                check=False,
            )
            assert result.returncode == 0, (
                result.stdout[-2000:],
                result.stderr[-2000:],
            )
            return output

        yield run


@pytest.fixture
def observe_services(monkeypatch):
    """Track actual factory results, keeping cleanup independent of test success."""
    services = []

    def watch(module):
        factory = module.get_application_service

        def observe(*args, **kwargs):
            service = factory(*args, **kwargs)
            services.append(service)
            return service

        monkeypatch.setattr(module, "get_application_service", observe)
        return services

    yield watch
    for service in services:
        service.close()
