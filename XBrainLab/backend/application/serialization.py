"""JSON-safe serialization helpers for application-service contracts."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from enum import Enum
from pathlib import PurePath
from typing import Any


def serialize_json_value(value: Any, *, _seen: set[int] | None = None) -> Any:
    """Convert application values to JSON-safe primitives.

    Application contracts use detached JSON-safe values. Unknown objects become
    explicit opaque descriptors instead of raw Python object references.
    """
    if isinstance(value, Enum):
        return serialize_json_value(value.value, _seen=_seen)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, PurePath):
        return os.fspath(value)

    seen = _seen if _seen is not None else set()
    identity = id(value)
    if identity in seen:
        return {"object_type": type(value).__name__, "repr": "<recursive>"}

    seen.add(identity)
    try:
        if is_dataclass(value) and not isinstance(value, type):
            return {
                item.name: serialize_json_value(getattr(value, item.name), _seen=seen)
                for item in fields(value)
            }
        if isinstance(value, dict):
            return {
                str(key): serialize_json_value(item, _seen=seen)
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple, set, frozenset)):
            return [serialize_json_value(item, _seen=seen) for item in value]
        if type(value).__module__.startswith("numpy"):
            for method in ("tolist", "item"):
                convert = getattr(value, method, None)
                if callable(convert):
                    return serialize_json_value(convert(), _seen=seen)
    finally:
        seen.remove(identity)

    return {
        "object_type": type(value).__name__,
        "repr": _safe_repr(value),
    }


def _safe_repr(value: Any) -> str:
    try:
        return repr(value)
    except Exception:
        return f"<{type(value).__name__}>"


def canonical_fingerprint_value(value: Any) -> Any:
    """Keep confirmation hashes stable across collection types and input order."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Mapping):
        return {
            str(key): canonical_fingerprint_value(item)
            for key, item in sorted(value.items(), key=lambda item: str(item[0]))
        }
    if isinstance(value, (list, tuple)):
        return [canonical_fingerprint_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        normalized = [canonical_fingerprint_value(item) for item in value]
        return sorted(normalized, key=lambda item: json.dumps(item, sort_keys=True))
    enum_value = getattr(value, "value", None)
    if isinstance(enum_value, (str, int, float, bool)):
        return enum_value
    return repr(value)


def fingerprint_value(value: Any) -> str:
    """Return a deterministic SHA-256 fingerprint for caller-owned scope data."""
    payload = json.dumps(
        canonical_fingerprint_value(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()
