"""Filesystem-level safety and source provenance for the shared manual launcher."""

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import ClassVar

import pytest

from scripts.dev import manual_environment as manual
from tests.unit.scripts.handoff_checkout import init_checkout


@pytest.fixture
def source(tmp_path, isolated_handoff_git_environment):
    root = tmp_path / "manual source"
    root.mkdir()
    init_checkout(root)
    (root / "pyproject.toml").write_text(
        "# 手測環境\n[project]\ndependencies = []\n", encoding="utf-8"
    )
    (root / "poetry.lock").write_text("package = []\n")
    (root / ".gitignore").write_text("build/\n")
    (root / "run.py").write_text("pass\n")
    guard = root / "scripts/validation/active_checkout.py"
    guard.parent.mkdir(parents=True)
    guard.write_text("pass\n")
    manual.git(root, "add", ".")
    manual.git(root, "commit", "-qm", "baseline")
    return root


def test_preflight_finds_the_target_revisions_checkout_guard(source):
    current = source / "scripts/validation/active_checkout.py"
    previous = source / "scripts/dev/active_checkout.py"
    current_sha = manual.git(source, "rev-parse", "HEAD")
    previous.parent.mkdir()
    current.rename(previous)
    manual.git(source, "add", "-A")
    manual.git(source, "commit", "-qm", "other directory")
    other_sha = manual.git(source, "rev-parse", "HEAD")
    assert manual.verify_environment(source, current_sha) == current
    assert manual.verify_environment(source, other_sha) == previous

    current.write_text("pass\n")
    manual.git(source, "add", ".")
    manual.git(source, "commit", "-qm", "ambiguous")
    with pytest.raises(RuntimeError, match="checkout guard"):
        manual.verify_environment(source, manual.git(source, "rev-parse", "HEAD"))


def test_exact_source_rejects_wrong_sha_and_dirty_files(source):
    sha = manual.git(source, "rev-parse", "HEAD")
    assert manual.verify_source(source, sha) == sha
    with pytest.raises(RuntimeError, match="SHA"):
        manual.verify_source(source, "0" * 40)
    (source / "run.py").write_text("changed\n")
    with pytest.raises(RuntimeError, match="modified"):
        manual.verify_source(source, sha)


def test_prepare_rejects_incompatible_lock_without_switching(source):
    previous = manual.git(source, "rev-parse", "HEAD")
    (source / "pyproject.toml").write_text(
        '[project]\ndependencies = ["xbrainlab-missing-test-package==1"]\n'
    )
    manual.git(source, "add", "pyproject.toml")
    manual.git(source, "commit", "-qm", "new dependency")
    target = manual.git(source, "rev-parse", "HEAD")
    manual.git(source, "checkout", "--detach", previous)
    with pytest.raises(RuntimeError, match="environment"):
        manual.prepare(source, target)
    assert manual.git(source, "rev-parse", "HEAD") == previous


def test_shared_lease_blocks_concurrent_launch_prepare_or_cleanup(source):
    with manual.manual_lock(source), pytest.raises(RuntimeError, match="in use"):  # noqa: SIM117 - failure must arise acquiring the second lease.
        with manual.manual_lock(source):
            pytest.fail("second owner admitted")
    with manual.manual_lock(source):
        pass


def test_cleanup_preview_acceptance_and_retained_evidence(source):
    sha = manual.git(source, "rev-parse", "HEAD")
    run = manual.create_run(source, sha)
    weights = run / "work" / "output" / "model.pth"
    weights.parent.mkdir()
    weights.write_bytes(b"generated model")
    log = run / "logs" / "app.log"
    log.parent.mkdir()
    log.write_text("diagnostic evidence")
    kept = source / "research.pth"
    kept.write_bytes(b"keep")
    assert manual.clean_run(source, sha, apply=False, accepted=False) == len(
        b"generated model"
    )
    assert weights.exists()
    with pytest.raises(RuntimeError, match="acceptance"):
        manual.clean_run(source, sha, apply=True, accepted=False)
    manual.clean_run(source, sha, apply=True, accepted=True)
    assert not weights.parent.exists()
    assert log.read_text() == "diagnostic evidence"
    assert kept.read_bytes() == b"keep"
    assert json.loads((run / "source.json").read_text())["sha"] == sha


def test_unowned_or_symlinked_output_cannot_be_cleaned(source, tmp_path):
    sha = manual.git(source, "rev-parse", "HEAD")
    run = manual.create_run(source, sha)
    outside = tmp_path / "research"
    outside.mkdir()
    (outside / "keep.pth").write_bytes(b"keep")
    try:
        (run / "work" / "output").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation unavailable")
    with pytest.raises(RuntimeError, match="link"):
        manual.clean_run(source, sha, apply=True, accepted=True)
    assert (outside / "keep.pth").read_bytes() == b"keep"


def test_run_identity_is_required_and_cannot_be_replaced(source):
    sha = manual.git(source, "rev-parse", "HEAD")
    run = manual.create_run(source, sha)
    (run / "source.json").write_text(json.dumps({"sha": "0" * 40}))
    with pytest.raises(RuntimeError, match="identity"):
        manual.clean_run(source, sha, apply=True, accepted=True)
    with pytest.raises(RuntimeError, match="identity"):
        manual.create_run(source, sha)


@pytest.mark.parametrize("sha", ["", "../data", "a" * 39, "a" * 41])
def test_invalid_source_cannot_address_cleanup_tree(source, sha):
    with pytest.raises(ValueError, match="SHA"):
        manual.clean_run(source, sha, apply=True, accepted=True)


def test_prepare_second_source_reuses_environment_without_installing(source):
    previous = manual.git(source, "rev-parse", "HEAD")
    (source / "run.py").write_text("pass  # next candidate\n")
    manual.git(source, "add", "run.py")
    manual.git(source, "commit", "-qm", "next")
    target = manual.git(source, "rev-parse", "HEAD")
    manual.prepare(source, previous)
    manual.prepare(source, target)
    assert manual.verify_source(source, target) == target
    assert not (source / ".venv").exists()


def test_source_symlink_is_rejected_before_mutation(source, tmp_path):
    alias = tmp_path / "alias"
    try:
        alias.symlink_to(source, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation unavailable")
    with pytest.raises(RuntimeError, match="link"):
        manual.prepare(alias, manual.git(source, "rev-parse", "HEAD"))


@pytest.mark.parametrize("in_run", [False, True])
def test_live_python_process_blocks_prepare_and_cleanup(source, in_run):
    sha = manual.git(source, "rev-parse", "HEAD")
    run = manual.create_run(source, sha)
    process = subprocess.Popen(  # noqa: S603 - owned waiting fixture process.
        [
            sys.executable,
            "-c",
            "import sys; print('ready', flush=True); sys.stdin.read()",
        ],
        cwd=run / "work" if in_run else source,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "ready"
        with pytest.raises(RuntimeError, match="in use"):
            manual.prepare(source, sha)
        with pytest.raises(RuntimeError, match="in use"):
            manual.clean_run(source, sha, apply=True, accepted=True)
    finally:
        process.communicate(timeout=10)
    manual.prepare(source, sha)


def test_installed_dependency_must_match_locked_version(source):
    (source / "pyproject.toml").write_text('[project]\ndependencies = ["pytest"]\n')
    (source / "poetry.lock").write_text(
        '[[package]]\nname = "pytest"\nversion = "0.0.1"\n'
    )
    manual.git(source, "add", ".")
    manual.git(source, "commit", "-qm", "incompatible lock")
    with pytest.raises(RuntimeError, match="not the candidate lock"):
        manual.verify_environment(source, manual.git(source, "rev-parse", "HEAD"))


def test_runtime_paths_isolate_manual_data_and_share_only_models(tmp_path):
    from XBrainLab import platform_paths

    run = tmp_path / "manual run"
    cache = tmp_path / "shared models"
    environment = manual.runtime_environment(run, cache)
    paths = platform_paths.UserPaths(environ=environment, system_name="Windows")
    for path in (paths.config, paths.data, paths.cache, paths.logs):
        assert path.is_relative_to(run)
    assert paths.models == cache / "models"
    assert environment["XBRAINLAB_RAG_CACHE_DIR"] == str(cache / "rag")
    assert environment["HF_HUB_OFFLINE"] == "1"
    assert not run.exists()  # Preflight path selection creates no dataset/settings.


@pytest.mark.parametrize(
    ("has_model", "embedding_ready", "expected_error"),
    (
        (True, False, None),
        (False, True, "Pinned local model cache is missing"),
    ),
)
def test_launch_requires_the_local_model_but_not_optional_rag_embedding(
    source,
    tmp_path_factory,
    has_model: bool,
    embedding_ready: bool,
    expected_error: str | None,
) -> None:
    """Exercise the real checkout guard and isolate process-wide Qt settings."""
    from tests.unit.llm.rag.support import write_embedding_snapshot
    from XBrainLab.llm.core import model_catalog
    from XBrainLab.llm.rag.config import RAGConfig

    cache = tmp_path_factory.mktemp("mc")
    if has_model:
        snapshot = model_catalog.model_snapshot_path(
            str(cache / "models"), model_catalog.PRIMARY_LOCAL_MODEL_ID
        )
        assert snapshot is not None
        snapshot = model_catalog.cache_io_path(snapshot)
        snapshot.mkdir(parents=True)
        (snapshot / "config.json").write_text("{}")
        (snapshot / "tokenizer_config.json").write_text("{}")
        (snapshot / "model.safetensors").write_bytes(b"weights")
    embedding_cache = cache / "rag" / "models"
    if embedding_ready:
        write_embedding_snapshot(embedding_cache)
    assert RAGConfig.embedding_cache_ready(embedding_cache) is embedding_ready

    repo = Path(manual.__file__).resolve().parents[2]
    for name in (
        "scripts/__init__.py",
        "scripts/dev/manual_environment.py",
        "scripts/validation/active_checkout.py",
        "XBrainLab/__init__.py",
        "XBrainLab/platform_paths.py",
        "XBrainLab/backend/__init__.py",
        "XBrainLab/backend/utils/__init__.py",
        "XBrainLab/backend/utils/check.py",
        "XBrainLab/backend/utils/filesystem_identity.py",
        "XBrainLab/backend/utils/posix_directory_events.py",
        "XBrainLab/llm/__init__.py",
        "XBrainLab/llm/core/__init__.py",
        "XBrainLab/llm/core/config.py",
        "XBrainLab/llm/core/model_catalog.py",
        "XBrainLab/llm/rag/__init__.py",
        "XBrainLab/llm/rag/config.py",
    ):
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repo / name, source / name)

    (source / "run.py").write_text("""
import os
from pathlib import Path
from PyQt6.QtCore import QSettings
assert os.environ["HF_HUB_OFFLINE"] == os.environ["TRANSFORMERS_OFFLINE"] == "1"
assert QSettings.defaultFormat() == QSettings.Format.IniFormat
settings = QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope, "probe", "probe")
from XBrainLab.llm.core.model_catalog import cache_io_path
settings_root = cache_io_path(Path.cwd().parent / "qt-settings")
settings_path = cache_io_path(settings.fileName())
assert settings_path.is_relative_to(settings_root)
settings.setValue("isolated", True)
settings.sync()
assert settings.status() == QSettings.Status.NoError and settings_path.is_file()
(Path.cwd() / "launched").write_text(str(Path(__file__).resolve()), encoding="utf-8")
""")
    manual.git(source, "add", ".")
    manual.git(source, "commit", "-qm", "manual launch probe")
    sha = manual.git(source, "rev-parse", "HEAD")
    probe = """
import os, sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from PyQt6.QtCore import QSettings
from scripts.dev import manual_environment as manual
from XBrainLab.llm.core import model_catalog

model_catalog.MIN_MODEL_WEIGHT_BYTES = 1
if os.name != "nt":
    manual.os = SimpleNamespace(name="nt", environ=os.environ, chdir=os.chdir)
    manual.manual_lock = lambda source: nullcontext()

def settings_state():
    settings = QSettings(QSettings.Format.IniFormat, QSettings.Scope.UserScope, "probe", "probe")
    return QSettings.defaultFormat(), settings.fileName()

initial = settings_state()
try:
    manual.launch(Path.cwd(), sys.argv[1], Path(sys.argv[2]))
except RuntimeError:
    assert settings_state() == initial
    raise
"""
    result = subprocess.run(  # noqa: S603 - fixed probe inside a temporary checkout
        [sys.executable, "-B", "-c", probe, sha, str(cache)],
        cwd=source,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    marker = model_catalog.cache_io_path(
        source / "build" / "manual-runs" / sha / "work" / "launched"
    )
    if expected_error is not None:
        assert result.returncode != 0
        assert (
            result.stderr.strip()
            .splitlines()[-1]
            .startswith(f"RuntimeError: {expected_error}")
        ), result.stderr
        assert not marker.exists()
    else:
        assert result.returncode == 0, result.stderr
        assert marker.read_text(encoding="utf-8") == str(source.resolve() / "run.py")


@pytest.mark.parametrize("same_user", [False, True])
def test_process_inspection_ignores_known_other_users_but_fails_closed_for_own(
    source, monkeypatch, same_user
):
    import psutil

    class InaccessibleProcess:
        pid = -1
        info: ClassVar[dict[str, str]] = {
            "name": "python",
            "username": psutil.Process().username() if same_user else "other-account",
        }

        def cwd(self):
            raise psutil.AccessDenied(self.pid)

    monkeypatch.setattr(psutil, "process_iter", lambda fields: [InaccessibleProcess()])
    if same_user:
        with pytest.raises(RuntimeError, match="Cannot verify"):
            manual._assert_idle(source)
    else:
        manual._assert_idle(source)
