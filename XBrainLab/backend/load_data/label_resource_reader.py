"""Bounded parser reader for preflight-admitted external label files."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from io import UnsupportedOperation
from pathlib import Path
from typing import Any

from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.exceptions import FileCorruptedError
from XBrainLab.backend.load_data import label_loader
from XBrainLab.backend.utils.filesystem_identity import filesystem_change_time_ns

from .file_observation import FileObservation
from .path_identity import (
    resolved_path_identity,
    resolved_path_value,
)
from .resource_reader import (
    AdmittedResourceReader,
)


class _BoundedBinaryReader:
    """Read/seek proxy that cannot cross the size admitted by preflight."""

    def __init__(self, handle: Any, *, limit_bytes: int) -> None:
        self._handle = handle
        self._limit_bytes = max(int(limit_bytes), 0)

    @property
    def name(self) -> str:
        return str(self._handle.name)

    @property
    def closed(self) -> bool:
        return bool(self._handle.closed)

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def fileno(self) -> int:
        raise UnsupportedOperation(
            "Raw file descriptors are unavailable on bounded label streams."
        )

    def tell(self) -> int:
        return int(self._handle.tell())

    def read(self, size: int = -1) -> bytes:
        remaining = max(self._limit_bytes - self.tell(), 0)
        bounded_size = remaining if size is None or size < 0 else min(size, remaining)
        return self._handle.read(bounded_size)

    def readline(self, size: int = -1) -> bytes:
        remaining = max(self._limit_bytes - self.tell(), 0)
        bounded_size = remaining if size is None or size < 0 else min(size, remaining)
        return self._handle.readline(bounded_size)

    def readinto(self, buffer: Any) -> int:
        payload = self.read(len(buffer))
        buffer[: len(payload)] = payload
        return len(payload)

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        if whence == os.SEEK_SET:
            target = int(offset)
        elif whence == os.SEEK_CUR:
            target = self.tell() + int(offset)
        elif whence == os.SEEK_END:
            target = self._limit_bytes + int(offset)
        else:
            raise ValueError(f"Unsupported seek mode: {whence}")
        if target < 0 or target > self._limit_bytes:
            raise PreconditionError(
                "A label parser attempted to read outside its admitted file bound.",
                diagnostics={
                    "code": "label_resource_read_out_of_bounds",
                    "requested_offset": target,
                    "admitted_bytes": self._limit_bytes,
                },
            )
        return int(self._handle.seek(target, os.SEEK_SET))

    def __iter__(self) -> _BoundedBinaryReader:
        return self

    def __next__(self) -> bytes:
        line = self.readline()
        if not line:
            raise StopIteration
        return line


def _optional_text(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


@dataclass(frozen=True, slots=True)
class LabelResourceSpec:
    """One external label path and its parser-affecting configuration."""

    path: str
    label_field: str | None = None
    anchor: str | None = None
    duration_field: str | None = None
    sequence_only: bool = False
    event_code: bool = False

    def normalized(self) -> LabelResourceSpec:
        return LabelResourceSpec(
            path=resolved_path_value(self.path),
            label_field=_optional_text(self.label_field),
            anchor=_optional_text(self.anchor),
            duration_field=_optional_text(self.duration_field),
            sequence_only=bool(self.sequence_only),
            event_code=bool(self.event_code),
        )


class AdmittedLabelResourceReader:
    """Materialize only specs in one exact admitted label-resource scope."""

    def __init__(
        self,
        resource_reader: AdmittedResourceReader,
        *,
        admitted_specs: dict[str, LabelResourceSpec],
    ) -> None:
        self._resource_reader = resource_reader
        self._admitted_specs = dict(admitted_specs)

    def load(self, path: str) -> Any:
        """Use only the parser settings bound to this exact path at admission."""
        key = resolved_path_identity(path)
        spec = self._admitted_specs.get(key)
        if spec is None:
            raise PreconditionError(
                f"Label resource was not admitted for this command: {path}.",
                diagnostics={"code": "label_resource_not_admitted", "path": key},
            )
        try:
            return label_loader.load_label_file(
                spec.path,
                label_field=spec.label_field,
                anchor=spec.anchor,
                duration_field=spec.duration_field,
                sequence_only=spec.sequence_only,
                event_code=spec.event_code,
                resource_reader=self,
            )
        except (PreconditionError, FileCorruptedError):
            raise
        except (EOFError, OSError, TypeError, ValueError) as exc:
            raise FileCorruptedError(spec.path, str(exc)) from exc

    @contextmanager
    def open_binary(self, path: str, *, purpose: str) -> Iterator[_BoundedBinaryReader]:
        """Open a stable file descriptor capped at its admitted byte length."""
        path_value = resolved_path_value(path)
        key = self._resource_reader.canonical_key(path_value)
        identity = self._resource_reader.admitted_files.get(key)
        if identity is None:
            raise PreconditionError(
                f"Label resource was not admitted: {path}.",
                diagnostics={
                    "code": "label_resource_not_admitted",
                    "path": path_value,
                    "parse_started": False,
                },
            )
        with self._resource_reader.guard([path_value], purpose=purpose):
            try:
                with open(path_value, "rb") as handle:
                    _assert_open_identity(handle, identity, path=path_value)
                    yield _BoundedBinaryReader(
                        handle,
                        limit_bytes=identity.file_bytes,
                    )
            except OSError as exc:
                raise PreconditionError(
                    f"Admitted label resource is no longer available: {path}.",
                    diagnostics={
                        "code": "label_resource_changed_after_admission",
                        "path": path_value,
                        "parse_started": False,
                    },
                ) from exc


def _assert_open_identity(
    handle: Any,
    admitted: FileObservation,
    *,
    path: str,
) -> None:
    opened = os.fstat(handle.fileno())
    observed = {
        "file_bytes": int(opened.st_size),
        "device": int(opened.st_dev),
        "inode": int(opened.st_ino),
        "mtime_ns": int(opened.st_mtime_ns),
        "ctime_ns": filesystem_change_time_ns(
            Path(path), opened, descriptor=handle.fileno()
        ),
    }
    expected = admitted.to_diagnostics()
    changed = [key for key, value in observed.items() if expected[key] != value]
    if changed:
        raise PreconditionError(
            f"A label resource changed after admission: {path}.",
            diagnostics={
                "code": "label_resource_changed_after_admission",
                "path": path,
                "parse_started": False,
                "changed_fields": changed,
            },
        )
