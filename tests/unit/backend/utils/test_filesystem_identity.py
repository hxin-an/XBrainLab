from __future__ import annotations

import ctypes
import gc
import inspect
import os
import sys
from contextlib import ExitStack
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import pytest

from XBrainLab.backend.utils import filesystem_identity
from XBrainLab.backend.utils.filesystem_identity import (
    FilesystemEntryIdentity,
    FilesystemIdentityError,
    StableDirectoryIdentity,
    capture_directory_identity,
    retain_directory_identity,
)


class _FakeHandle:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (r"C:\runs\fold\..\model", r"\\?\C:\runs\model"),
        (r"\\server\share\runs\model", r"\\?\UNC\server\share\runs\model"),
        (r"\\?\C:\runs\model", r"\\?\C:\runs\model"),
        (r"\\?\UNC\server\share\model", r"\\?\UNC\server\share\model"),
    ],
)
def test_windows_io_spelling_preserves_drive_and_unc_namespaces(path, expected):
    assert filesystem_identity._windows_extended_path(path) == expected


def test_directory_snapshot_rejects_same_path_replacement(tmp_path: Path) -> None:
    target = tmp_path / "output"
    target.mkdir()
    snapshot = capture_directory_identity(target)
    target.rename(tmp_path / "displaced")
    target.mkdir()

    with pytest.raises(FilesystemIdentityError, match="identity changed"):
        retain_directory_identity(target, expected=snapshot)


@pytest.mark.platform_contract
def test_repeated_artifact_reads_release_operation_resources(tmp_path: Path) -> None:
    artifact = tmp_path / "artifact.bin"
    artifact.write_bytes(b"data")
    snapshot = capture_directory_identity(tmp_path)

    def read_artifact() -> None:
        with (
            retain_directory_identity(tmp_path, expected=snapshot) as identity,
            identity.open_existing_binary(artifact) as stream,
        ):
            assert stream.read() == b"data"
        assert stream.closed
        assert identity.closed

    def live_native_types() -> int:
        gc.collect()
        return sum(
            1
            for obj in gc.get_objects()
            if issubclass(type(obj), type(ctypes.Structure))
            and issubclass(obj, ctypes.Structure)
            and obj.__module__ == filesystem_identity.__name__
        )

    read_artifact()
    initial = live_native_types() if os.name == "nt" else None
    for _ in range(4):
        read_artifact()
    if initial is not None:
        assert live_native_types() == initial


@pytest.mark.platform_contract
def test_directory_lease_rejects_or_detects_rename(tmp_path: Path) -> None:
    target = tmp_path / "original"
    moved = tmp_path / "moved"
    target.mkdir()
    snapshot = capture_directory_identity(target)
    with retain_directory_identity(target, expected=snapshot) as identity:
        if os.name == "nt":
            with pytest.raises(PermissionError) as error:
                target.rename(moved)
            assert error.value.winerror == 32  # ERROR_SHARING_VIOLATION
        else:
            target.rename(moved)
            with pytest.raises(FilesystemIdentityError, match="identity changed"):
                identity.assert_matches(target)
    if os.name == "nt":
        target.rename(moved)
    assert moved.is_dir()


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name != "posix", reason="POSIX directory identity contract")
def test_non_windows_directory_identity_revalidates_normally(tmp_path: Path) -> None:
    with retain_directory_identity(tmp_path) as identity:
        identity.assert_matches(tmp_path)

    assert identity.closed is True


def test_windows_batch_pins_distinct_case_paths_and_releases_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = PureWindowsPath(r"\\wsl.localhost\Ubuntu\data")
    directories = [str(root / name) for name in ("Active", "active", "missing")]
    opened: dict[str, _FakeHandle] = {}

    def open_directory(path: PureWindowsPath, *, prevent_replacement: bool):
        assert prevent_replacement
        assert str(path) not in opened
        if path.name == "missing":
            assert all(not handle.closed for handle in opened.values())
            raise FileNotFoundError(str(path))
        handle = _FakeHandle()
        opened[str(path)] = handle
        return handle

    monkeypatch.setattr(filesystem_identity, "_is_windows", lambda: True)
    monkeypatch.setattr(filesystem_identity, "Path", PureWindowsPath)
    monkeypatch.setattr(filesystem_identity, "_canonical_directory", str)
    monkeypatch.setattr(
        filesystem_identity, "_open_windows_directory_handle", open_directory
    )
    with pytest.raises(FileNotFoundError), ExitStack() as stack:
        filesystem_identity.guard_source_directories(directories, stack)

    assert set(opened) == {root.anchor, str(root), *directories[:2]}
    assert all(handle.closed for handle in opened.values())


def test_simulated_windows_ancestor_replacement_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    canonical = filesystem_identity._canonical_directory(tmp_path)
    root = FilesystemEntryIdentity(path="root", device=1, file_id=10)
    target = FilesystemEntryIdentity(path=canonical, device=1, file_id=20)
    replaced_root = FilesystemEntryIdentity(path="root", device=1, file_id=99)
    handle = _FakeHandle()
    snapshots = iter(((root, target), (replaced_root, target)))

    monkeypatch.setattr(filesystem_identity, "_is_windows", lambda: True)
    monkeypatch.setattr(
        filesystem_identity,
        "_retain_windows_identity_chain",
        lambda _path: ((root, target), (handle,)),
    )
    monkeypatch.setattr(
        filesystem_identity,
        "_capture_windows_identity_chain",
        lambda _path: next(snapshots),
    )

    identity = retain_directory_identity(tmp_path)
    assert handle.closed is False

    with pytest.raises(FilesystemIdentityError, match="identity changed"):
        identity.assert_matches(tmp_path)

    assert handle.closed is False
    identity.close()
    assert handle.closed is True


def test_simulated_windows_artifact_open_uses_native_leaf_descriptor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact = tmp_path / "artifact.bin"
    artifact.write_bytes(b"artifact")
    canonical = filesystem_identity._canonical_directory(tmp_path)
    entry = FilesystemEntryIdentity(path=canonical, device=1, file_id=20)
    calls: list[tuple[Path, bool]] = []

    monkeypatch.setattr(
        filesystem_identity,
        "_capture_windows_identity_chain",
        lambda _path: (entry,),
    )

    def open_native(path: Path, *, create_new: bool) -> int:
        calls.append((path, create_new))
        return os.open(path, os.O_RDONLY)

    monkeypatch.setattr(
        filesystem_identity,
        "_open_windows_artifact_descriptor",
        open_native,
    )
    identity = StableDirectoryIdentity(canonical, (entry,), windows=True)

    with identity.open_existing_binary(artifact) as stream:
        assert stream.read() == b"artifact"

    identity.close()
    assert calls == [(artifact, False)]


def test_windows_native_leaf_opener_keeps_reparse_and_hardlink_guards() -> None:
    source = inspect.getsource(filesystem_identity._open_windows_artifact_descriptor)

    assert "file_flag_open_reparse_point" in source
    assert "_WINDOWS_FILE_ATTRIBUTE_REPARSE_POINT" in source
    assert "nNumberOfLinks" in source
    assert "open_osfhandle" in source


@pytest.mark.parametrize(
    ("root", "error_code", "inode", "expected_error"),
    [
        (r"\\wsl.localhost\Ubuntu", 50, 2**34 + 19, None),
        (r"\\wsl$\Ubuntu", 50, 0, FilesystemIdentityError),
        (r"\\wsl.localhost\Ubuntu", 5, 18, OSError),
        (r"\\backup\share", 50, 18, OSError),
        (r"C:\\", 50, 18, OSError),
    ],
)
def test_directory_handle_identity_requires_a_supported_provider_and_file_id(
    monkeypatch, root, error_code, inode, expected_error
) -> None:
    def get_legacy_information(handle, result):
        assert handle == 27
        info = result._obj
        info.dwFileAttributes = 0x10
        info.dwVolumeSerialNumber = 41
        info.nFileIndexHigh = inode >> 32
        info.nFileIndexLow = inode & 0xFFFFFFFF
        return True

    def get_extended_information(handle, _kind, _result, _size):
        assert handle == 27
        return False

    kernel = SimpleNamespace(
        GetFileInformationByHandle=get_legacy_information,
        GetFileInformationByHandleEx=get_extended_information,
    )
    monkeypatch.setattr(filesystem_identity, "_load_windows_dll", lambda _name: kernel)
    monkeypatch.setattr(
        filesystem_identity, "_get_windows_last_error", lambda: error_code
    )
    monkeypatch.setattr(
        filesystem_identity,
        "_windows_error",
        lambda code: OSError(code, "native directory query failed"),
    )
    path = PureWindowsPath(root, "Study")
    handle = filesystem_identity._WindowsDirectoryHandle(27)
    if expected_error:
        with pytest.raises(expected_error):
            filesystem_identity._windows_handle_identity(path, handle)
    else:
        identity = filesystem_identity._windows_handle_identity(path, handle)
        assert (identity.device, identity.file_id) == (41, inode)


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name != "posix", reason="POSIX directory notifications")
def test_directory_monitor_allows_neighbours_but_detects_restored_ancestor(
    tmp_path: Path,
) -> None:
    root = tmp_path / "recordings"
    leaf = root / "sub-01"
    leaf.mkdir(parents=True)
    with ExitStack() as stack:
        moved = filesystem_identity.guard_source_directories([str(leaf)], stack)
        (leaf / "notes.txt").touch()
        assert not moved()
        root.rename(tmp_path / "parked").rename(root)
        assert moved()


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name != "posix", reason="POSIX directory permissions")
def test_traversable_shared_parent_does_not_require_a_directory_listing(
    tmp_path: Path,
) -> None:
    shared = tmp_path / "shared"
    leaf = shared / "public"
    leaf.mkdir(parents=True)
    shared.chmod(0o111)
    try:
        with ExitStack() as stack:
            moved = filesystem_identity.guard_source_directories([str(leaf)], stack)
            neighbour = tmp_path / "notes.txt"
            neighbour.touch()
            neighbour.rename(tmp_path / "unrelated.txt").unlink()
            assert not moved()
            shared.rename(tmp_path / "shifted").rename(shared)
            assert moved()
    finally:
        shared.chmod(0o700)


@pytest.mark.platform_contract
@pytest.mark.skipif(sys.platform != "linux", reason="Linux inotify instance limit")
def test_import_checks_directory_versions_when_inotify_instances_run_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    def exhausted(flags):
        ctypes.set_errno(errno.EMFILE)
        return -1

    leaf = tmp_path / "recordings"
    leaf.mkdir()
    with ExitStack() as stack:
        with monkeypatch.context() as patch:
            patch.setattr(
                ctypes,
                "CDLL",
                lambda *a, **kw: SimpleNamespace(inotify_init1=exhausted),
            )
            moved = filesystem_identity.guard_source_directories([str(leaf)], stack)
        assert not moved()
        leaf.rename(tmp_path / "previous")
        leaf.mkdir()
        assert moved()
