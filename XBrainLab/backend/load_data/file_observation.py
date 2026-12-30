"""File observations shared by import resource admission and sidecar caching."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from XBrainLab.backend.utils.filesystem_identity import filesystem_change_time_ns

_PROBE_BYTES = 4096


def stat_change_time_is_reliable() -> bool:
    """Return whether ``st_ctime`` tracks content-changing metadata updates."""
    # Native Windows exposes creation time as st_ctime. A same-size rewrite can
    # therefore restore mtime and evade a stat-only cache check. In that
    # environment candidate content digests must be recomputed instead of reused.
    return os.name != "nt"


@dataclass(frozen=True, slots=True)
class FileObservation:
    """Filesystem observations from the opened file descriptor."""

    file_bytes: int
    device: int
    inode: int
    mtime_ns: int
    ctime_ns: int
    content_probe_sha256: str

    @classmethod
    def from_stat(
        cls, value: os.stat_result, probe: str, change_time_ns: int
    ) -> FileObservation:
        return cls(
            file_bytes=value.st_size,
            device=value.st_dev,
            inode=value.st_ino,
            mtime_ns=value.st_mtime_ns,
            ctime_ns=change_time_ns,
            content_probe_sha256=probe,
        )

    def to_diagnostics(self) -> dict[str, int | str]:
        return {
            "file_bytes": self.file_bytes,
            "device": self.device,
            "inode": self.inode,
            "mtime_ns": self.mtime_ns,
            "ctime_ns": self.ctime_ns,
            "content_probe_sha256": self.content_probe_sha256,
        }


def file_stat_key(value: os.stat_result) -> tuple[int, int, int, int]:
    """Compare path and descriptor channels without conflating their ctime views."""
    return (
        int(value.st_dev),
        int(value.st_ino),
        int(value.st_size),
        int(value.st_mtime_ns),
    )


def observation_key(
    path: Path,
    value: os.stat_result,
    *,
    descriptor: int | None = None,
) -> tuple[int, int, int, int, int]:
    """Require one observation channel to retain its complete metadata token."""
    return (
        *file_stat_key(value),
        filesystem_change_time_ns(path, value, descriptor=descriptor),
    )


class ParsedContentTooLargeError(OSError):
    """Signal that a caller should use its existing streaming fallback."""


class NonRegularFileError(OSError):
    """The path was never eligible for a payload read."""


class FileChangedDuringReadError(OSError):
    """A path or opened descriptor no longer identifies the original input."""


@contextmanager
def open_stable_file(
    path: Path,
    *,
    match_entry: bool = True,
    max_file_bytes: int | None = None,
    admitted: FileObservation | None = None,
) -> Iterator[tuple[BinaryIO, os.stat_result, int]]:
    """Reject substitutions and require each observation channel to stay stable.

    Parser cache lookups tolerate mounts with different stat and fstat metadata.
    Authoritative admission and recipe reads additionally bind the descriptor to
    the path before reading any bytes. Only ctime can differ across channels.
    """
    entry = path.lstat()
    if stat.S_ISLNK(entry.st_mode) or getattr(entry, "st_file_attributes", 0) & getattr(
        stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400
    ):
        raise NonRegularFileError(
            f"file was replaced by a symbolic link or reparse point: {path}."
        )
    if not stat.S_ISREG(entry.st_mode):
        raise NonRegularFileError(f"path is not a file: {path}.")
    if max_file_bytes is not None and entry.st_size > max_file_bytes:
        raise ParsedContentTooLargeError(
            f"parsed content source exceeds {max_file_bytes} bytes: {path}"
        )
    entry_key = observation_key(path, entry)
    fd = os.open(
        path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        stream = os.fdopen(fd, "rb")
    except BaseException:
        with suppress(OSError):
            os.close(fd)
        raise
    with stream:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise NonRegularFileError(f"path is not a file: {path}.")
        if (match_entry or admitted is not None) and file_stat_key(opened) != entry_key[
            :-1
        ]:
            raise FileChangedDuringReadError(f"source changed before reading: {path}")
        opened_key = observation_key(path, opened, descriptor=fd)
        if admitted is not None and opened_key != (
            admitted.device,
            admitted.inode,
            admitted.file_bytes,
            admitted.mtime_ns,
            admitted.ctime_ns,
        ):
            raise FileChangedDuringReadError(f"source changed after admission: {path}")
        yield stream, opened, opened_key[-1]
        finished_key = observation_key(path, os.fstat(fd), descriptor=fd)
    if opened_key != finished_key or entry_key != observation_key(path, path.lstat()):
        raise FileChangedDuringReadError(
            f"parsed content source changed while reading: {path}"
        )


def content_probe_sha256(handle: BinaryIO, file_bytes: int) -> str:
    """Hash a bounded content probe without materializing the whole EEG file."""
    digest = hashlib.sha256()
    digest.update(str(file_bytes).encode("ascii"))
    if file_bytes <= _PROBE_BYTES * 2:
        digest.update(handle.read(file_bytes))
        return digest.hexdigest()
    digest.update(handle.read(_PROBE_BYTES))
    handle.seek(file_bytes - _PROBE_BYTES)
    digest.update(handle.read(_PROBE_BYTES))
    return digest.hexdigest()
