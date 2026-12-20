"""Shared path policy for XBrainLab test processes."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
from collections.abc import Sequence
from hashlib import sha256
from pathlib import Path


def default_pytest_result_path() -> Path | None:
    """Use the caller's evidence destination when --result-json is omitted."""
    configured = os.environ.get("XBL_PYTEST_RESULT_JSON", "").strip()
    return Path(configured) if configured else None


def select_test_temp_root(repo_root: Path) -> Path:
    """Choose a fast test root without expanding the WSL system VHD."""
    override = os.environ.get("XBRAINLAB_TEST_TMPDIR")
    if override:
        return Path(override).expanduser().resolve()

    resolved_repo = repo_root.resolve()
    shared_memory_root = Path("/dev/shm")  # noqa: S108 - bounded WSL tmpfs
    if (
        sys.platform == "linux"
        and os.environ.get("WSL_DISTRO_NAME")
        and shared_memory_root.is_dir()
        and os.access(shared_memory_root, os.W_OK)
    ):
        repo_digest = sha256(str(resolved_repo).encode("utf-8")).hexdigest()[:12]
        user_id = getattr(os, "getuid", lambda: 0)()
        return shared_memory_root / (f"xbrainlab-pytest-{user_id}-{repo_digest}")
    return resolved_repo / ".test-tmp"


def configure_test_temp_root(repo_root: Path) -> Path:
    """Apply the selected root to Python and child test processes."""
    test_temp_root = select_test_temp_root(repo_root)
    test_temp_root.mkdir(parents=True, exist_ok=True)
    os.environ["TMPDIR"] = str(test_temp_root)
    tempfile.tempdir = str(test_temp_root)
    return test_temp_root


_SHARD_PREFIX = "pytest-run-"


def explicit_basetemp(args: Sequence[str]) -> bool:
    return "--basetemp" in os.environ.get("PYTEST_ADDOPTS", "") or any(
        arg == "--basetemp" or arg.startswith("--basetemp=") for arg in args
    )


def windows_shard_basetemp(args: Sequence[str]) -> Path | None:
    """Avoid pytest-of-USERNAME/pytest-N pushing model fixtures past MAX_PATH."""
    root = os.environ.get("XBRAINLAB_TEST_TMPDIR")
    if sys.platform != "win32" or not root or explicit_basetemp(args):
        return None
    if not Path(root).name.startswith(_SHARD_PREFIX):
        return None
    # pytest clears basetemp, so allocate a fresh child, never the shard root.
    return Path(tempfile.mkdtemp(prefix="", dir=root))


def create_owned_pytest_temp_root(test_temp_root: Path) -> Path:
    """Create one runner-owned child root safe to remove after a passed shard."""
    return Path(tempfile.mkdtemp(prefix=_SHARD_PREFIX, dir=test_temp_root))


def remove_owned_pytest_temp_root(test_temp_root: Path, owned_root: Path) -> None:
    """Remove only a direct, non-symlink child created for this runner."""
    import shutil

    if os.name == "nt":
        from XBrainLab.backend.utils.filesystem_identity import _windows_extended_path

        # Descendants can exceed MAX_PATH even when the shard root is short.
        test_temp_root = Path(_windows_extended_path(test_temp_root))
        owned_root = Path(_windows_extended_path(owned_root))

    root = test_temp_root.resolve()
    if owned_root.is_symlink() or owned_root.parent.resolve() != root:
        return
    if not owned_root.name.startswith(_SHARD_PREFIX) or not owned_root.is_dir():
        return
    if (
        getattr(owned_root.lstat(), "st_file_attributes", 0)
        & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        return

    def retry_owned_readonly_remove(function, path, _exc_info) -> None:
        candidate = Path(path)
        if candidate.is_symlink() or not candidate.resolve().is_relative_to(
            owned_root.resolve()
        ):
            raise PermissionError(f"Refused cleanup outside owned pytest root: {path}")
        os.chmod(candidate, candidate.stat().st_mode | stat.S_IWRITE)
        function(path)

    shutil.rmtree(owned_root, onerror=retry_owned_readonly_remove)


def matplotlib_cache_root(
    test_temp_root: Path,
    *,
    process_id: int | None = None,
) -> Path:
    """Return a process-owned Matplotlib cache below the test root."""
    owner = os.getpid() if process_id is None else process_id
    return test_temp_root / f"matplotlib-{owner}"
