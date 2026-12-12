"""File observations shared by import resource admission and sidecar caching."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from XBrainLab.backend.utils.filesystem_identity import filesystem_change_time_ns

_PROBE_BYTES = 4096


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
