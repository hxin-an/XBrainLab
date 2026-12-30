"""Local evidence publication shared by standalone and CI runners."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class JsonDocument:
    """Keep the exact bytes that supplied an evidence object and its digest."""

    content: bytes
    payload: dict[str, Any]

    @classmethod
    def read(cls, path: Path) -> JsonDocument:
        content = path.read_bytes()
        payload = json.loads(content.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Expected a JSON object")
        return cls(content, payload)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.content).hexdigest()


def same_json(actual: object, expected: object) -> bool:
    # JSON equality must distinguish boolean decisions from numeric 0 and 1.
    return json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)


def write_text_atomic(
    path: Path, encoded: str, *, newline: str | None = "", sync: bool = True
) -> None:
    """Replace a report with a private sibling file, cleaning up on failures."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            newline=newline,
            encoding="utf-8",
            dir=path.parent,
            prefix=".",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(encoded)
            if sync:
                handle.flush()
                os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise


def write_json_atomic(
    path: Path,
    payload: Mapping[str, Any],
    *,
    sync: bool = False,
    ensure_ascii: bool = True,
    sort_keys: bool = True,
) -> None:
    """Use platform newlines and retain each evidence format's JSON encoding."""
    encoded = json.dumps(
        dict(payload), indent=2, ensure_ascii=ensure_ascii, sort_keys=sort_keys
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, encoded + "\n", newline=None, sync=sync)


def file_sha256(path: Path) -> str:
    """Stream one file when only the digest is required for evidence."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def source_file_digests(path: Path, source_algorithm: str) -> tuple[int, str, str]:
    """Count the bytes shared by the evidence and source digests."""
    sha256 = hashlib.sha256()
    secondary = None if source_algorithm == "sha256" else hashlib.new(source_algorithm)
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            size += len(chunk)
            sha256.update(chunk)
            if secondary is not None:
                secondary.update(chunk)
    digest = sha256.hexdigest()
    return size, digest, secondary.hexdigest() if secondary is not None else digest
