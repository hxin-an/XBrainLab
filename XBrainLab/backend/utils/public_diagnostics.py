"""Central privacy boundary for logs and public diagnostic payloads."""

from __future__ import annotations

import builtins
import json
import os
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import Enum
from itertools import islice
from pathlib import PosixPath, PurePosixPath, PureWindowsPath, WindowsPath
from typing import Any, cast
from urllib.parse import unquote

from . import diagnostic_identifiers as identifiers
from . import diagnostic_text as clean


class DiagnosticDisclosure(str, Enum):
    """Explicit disclosure mode for diagnostic rendering."""

    PUBLIC = "public"
    DETAILED = "detailed"


class DiagnosticTextLayout(str, Enum):
    """Allowed layout for sanitized diagnostic text."""

    PRESERVE_LINES = "preserve_lines"
    SINGLE_LINE = "single_line"


class _Field(str, Enum):
    PUBLIC = "public"
    SECRET = "secret"  # noqa: S105 - sensitivity classification
    IDENTITY = "identity"
    GROUPED_IDENTITIES = "grouped_identities"
    PATH = "path"

    @property
    def identifies_subjects(self) -> bool:
        return self in (_Field.IDENTITY, _Field.GROUPED_IDENTITIES)


REDACTED_PATH_MARKER = identifiers.REDACTED_PATH_MARKER
REDACTED_SECRET_MARKER = clean.REDACTED_SECRET_MARKER
REDACTED_EMAIL_MARKER = clean.REDACTED_EMAIL_MARKER
PUBLIC_DIAGNOSTIC_MAX_INPUT_BYTES = 128 * 1024
PUBLIC_DIAGNOSTIC_MAX_CONTAINER_DEPTH = 16
PUBLIC_DIAGNOSTIC_MAX_CONTAINER_ITEMS = 256
PUBLIC_DIAGNOSTIC_MAX_TOTAL_NODES = 2_048
PUBLIC_DIAGNOSTIC_MAX_OUTPUT_BYTES = 256 * 1024
PUBLIC_DIAGNOSTIC_CYCLE_MARKER = "[CYCLE]"
PUBLIC_DIAGNOSTIC_SHARED_MARKER = "[SHARED]"
PUBLIC_DIAGNOSTIC_TRUNCATED_MARKER = "[TRUNCATED]"
PUBLIC_DIAGNOSTIC_TRUNCATED_ITEMS_KEY = "[TRUNCATED_ITEMS]"
PUBLIC_DIAGNOSTIC_UNSUPPORTED_MARKER = "[UNSUPPORTED_VALUE]"

_SAFE_PATH_TYPES = (PosixPath, WindowsPath, PurePosixPath, PureWindowsPath)
_SAFE_BUILTIN_EXCEPTION_TYPES = tuple(
    (value, name)
    for name, value in vars(builtins).items()
    if type(value) is type and issubclass(value, BaseException)
)
_SAFE_CONTAINER_TYPES = (dict, list, tuple, set)
_SAFE_PRIMITIVE_TYPES = (bool, int, float)
_MAX_SAFE_PRIMITIVE_TEXT_BYTES = 4 * 1024
_PERCENT_ENCODED_CANDIDATE_PATTERN = re.compile(
    r"""(?ix)
    (?P<encoded>
        (?<![A-Z0-9%])
        (?:[A-Z0-9._~+-]|%[0-9A-F]{2})+
    )
    """
)
_PERCENT_ENCODED_LABEL_ASSIGNMENT_PATTERN = re.compile(
    r"""(?ix)
    (?P<encoded>
        (?<![\w])
        [A-Z0-9._~+\-]*
        %[0-9A-F]{2}
        (?:
            [A-Z0-9._~+\-]
            |
            %[0-9A-F]{2}
        )*
        \s*(?:=|:)\s*
        [^\r\n,;&}\]]+?
        (?=
            $
            |
            [,;&}\]]
            |
            [.!?\u3002\uFF01\uFF1F](?=\s+\S|\s*$)
        )
    )
    """
)
_PERCENT_ESCAPE_PATTERN = re.compile(r"(?i)%[0-9A-F]{2}")
_NESTED_PERCENT_ESCAPE_PATTERN = re.compile(r"(?i)%(?:25)+(?P<byte>[0-9A-F]{2})")
_IDENTITY_VALUE_KEY_PATTERN = re.compile(
    r"(?i)^(?:values?|ids?|identifiers?|names?|"
    r"(?:display|full)[_-]?names?)$"
)
_IDENTITY_METADATA_KEYS = frozenset(
    {
        "age",
        "available",
        "confidence",
        "count",
        "decision",
        "field",
        "missing",
        "optional",
        "reason",
        "required",
        "source",
        "status",
        "sex",
    }
)
_PATH_KEY_PATTERN = re.compile(
    r"(?ix)^(?:"
    r"path|paths|filepath|file_path|source_path|target_path|"
    r"directory|output_dir|cache_dir|root|file|files"
    r")$"
)
_NORMALIZED_SECRET_KEY_SUFFIXES = (
    "apikey",
    "authorization",
    "credential",
    "credentials",
    "cookie",
    "cookies",
    "password",
    "passwd",
    "privatekey",
    "secret",
    "secretkey",
    "token",
)
_NORMALIZED_IDENTITY_PREFIXES = (
    "client",
    "clients",
    "patient",
    "patients",
    "participant",
    "participants",
    "subject",
    "subjects",
)
_NORMALIZED_IDENTITY_SUFFIXES = frozenset(
    {
        "code",
        "codes",
        "id",
        "identifier",
        "identifiers",
        "identity",
        "identities",
        "ids",
        "name",
        "names",
        "uuid",
        "uuids",
    }
)
_NORMALIZED_PATH_KEYS = frozenset(
    {
        "cachedir",
        "directory",
        "dir",
        "file",
        "filename",
        "filenames",
        "files",
        "filepath",
        "filepaths",
        "outputdir",
        "path",
        "paths",
        "root",
        "sourcepath",
        "targetpath",
    }
)
_NORMALIZED_PATH_SUFFIXES = (
    "directory",
    "directories",
    "filename",
    "filenames",
    "filepath",
    "filepaths",
    "path",
    "paths",
)


def public_diagnostic_text(
    value: object,
    *,
    disclosure: DiagnosticDisclosure = DiagnosticDisclosure.PUBLIC,
    layout: DiagnosticTextLayout = DiagnosticTextLayout.PRESERVE_LINES,
) -> str:
    """Render diagnostic text without default private-data disclosure."""
    mode = _require_disclosure(disclosure)
    text_layout = _require_layout(layout)
    text = clean.remove_controls(
        clean.truncate_text(
            _diagnostic_text_input(value),
            PUBLIC_DIAGNOSTIC_MAX_INPUT_BYTES,
        ),
    )
    text = _redact_percent_encoded_sensitive_text(text, disclosure=mode)
    text = clean.redact_secrets(text)
    text = clean.redact_emails(text)
    if mode is DiagnosticDisclosure.PUBLIC:
        text = identifiers.redact_paths(text)
        text = identifiers.redact_subjects(text)
    rendered = clean.remove_controls(
        text, preserve_lines=text_layout is DiagnosticTextLayout.PRESERVE_LINES
    )
    return clean.truncate_text(rendered, PUBLIC_DIAGNOSTIC_MAX_INPUT_BYTES)


def public_diagnostic_value(
    value: Any,
    *,
    field_name: str | None = None,
    disclosure: DiagnosticDisclosure = DiagnosticDisclosure.PUBLIC,
) -> Any:
    """Recursively project structured diagnostics onto the disclosure boundary."""
    context = _ProjectionContext(_require_disclosure(disclosure))
    field = _normalized_field_name(field_name) if field_name is not None else ""
    return _fit_serialized_output(
        context.project(value, _diagnostic_field_sensitivity(field))
    )


def _require_disclosure(value: DiagnosticDisclosure) -> DiagnosticDisclosure:
    if type(value) is not DiagnosticDisclosure:
        raise TypeError("Diagnostic disclosure must be an explicit enum value.")
    return value


def _require_layout(value: DiagnosticTextLayout) -> DiagnosticTextLayout:
    if type(value) is not DiagnosticTextLayout:
        raise TypeError("Diagnostic text layout must be an explicit enum value.")
    return value


def _redact_percent_encoded_sensitive_text(
    text: str,
    *,
    disclosure: DiagnosticDisclosure,
) -> str:
    if _PERCENT_ESCAPE_PATTERN.search(text) is None:
        return text

    def replace(match: re.Match[str]) -> str:
        return _redact_percent_encoded_candidate(
            match.group("encoded"),
            disclosure=disclosure,
        )

    text = _PERCENT_ENCODED_LABEL_ASSIGNMENT_PATTERN.sub(replace, text)
    return _PERCENT_ENCODED_CANDIDATE_PATTERN.sub(replace, text)


def _redact_percent_encoded_candidate(
    encoded: str,
    *,
    disclosure: DiagnosticDisclosure,
) -> str:
    if _PERCENT_ESCAPE_PATTERN.search(encoded) is None:
        return encoded
    decoded = _NESTED_PERCENT_ESCAPE_PATTERN.sub(
        lambda nested: f"%{nested.group('byte')}",
        encoded,
    )
    for _ in range(2):
        candidate = unquote(decoded)
        if candidate == decoded:
            break
        decoded = candidate
    decoded = clean.remove_controls(
        decoded,
    )

    redacted_secret = clean.redact_secrets(decoded)
    if redacted_secret != decoded:
        return redacted_secret
    redacted_email = clean.redact_emails(decoded)
    if redacted_email != decoded:
        return redacted_email
    if disclosure is DiagnosticDisclosure.DETAILED:
        return encoded
    redacted_path = identifiers.redact_paths(decoded)
    if redacted_path != decoded:
        return redacted_path
    redacted_identity = identifiers.redact_subjects(decoded)
    return redacted_identity if redacted_identity != decoded else encoded


def _diagnostic_text_input(
    value: object,
    parents: tuple[int, ...] = (),
    budget: Iterator[int] | None = None,
) -> str:
    if type(value) is str:
        return value
    if _has_exact_type(value, _SAFE_PATH_TYPES):
        return _pathlike_text(cast(os.PathLike[str] | os.PathLike[bytes], value))
    if value is None or _has_exact_type(value, _SAFE_PRIMITIVE_TYPES):
        rendered = _safe_primitive_text(
            cast(bool | int | float | None, value),
            max_bytes=_MAX_SAFE_PRIMITIVE_TEXT_BYTES,
        )
        return rendered or PUBLIC_DIAGNOSTIC_UNSUPPORTED_MARKER
    value_type = type(value)
    exception_name = _safe_builtin_exception_type_name(value_type)
    if exception_name is not None:
        args = cast(Any, BaseException.args).__get__(value, value_type)
        if type(args) is not tuple:
            return PUBLIC_DIAGNOSTIC_UNSUPPORTED_MARKER
        # Exception arguments can be cyclic or reuse a deeply branching error.
        # Keep repeated siblings readable, but bound their combined traversal.
        if id(value) in parents:
            return PUBLIC_DIAGNOSTIC_CYCLE_MARKER
        if len(parents) >= PUBLIC_DIAGNOSTIC_MAX_CONTAINER_DEPTH:
            return PUBLIC_DIAGNOSTIC_TRUNCATED_MARKER
        if budget is None:
            budget = iter(range(PUBLIC_DIAGNOSTIC_MAX_TOTAL_NODES))
        parents = (*parents, id(value))
        parts = []
        for item in args[:8]:
            if next(budget, None) is None:
                parts.append(PUBLIC_DIAGNOSTIC_TRUNCATED_MARKER)
                break
            child = _diagnostic_text_input(item, parents, budget)
            parts.append(clean.truncate_text(child, 4096))
        detail = ", ".join(parts)
        return f"{exception_name}: {detail}" if detail else exception_name
    return PUBLIC_DIAGNOSTIC_UNSUPPORTED_MARKER


def safe_exception_type_name(error: BaseException) -> str:
    """Return a bounded exception label without consulting the dynamic class."""
    exception_name = _safe_builtin_exception_type_name(type(error))
    return exception_name or "Exception"


def public_exception_message(
    error: BaseException,
    *,
    fallback: str = PUBLIC_DIAGNOSTIC_UNSUPPORTED_MARKER,
) -> str:
    """Return one sanitized built-in exception message or a fixed fallback."""
    value_type = type(error)
    if _safe_builtin_exception_type_name(value_type) is None:
        return fallback
    args = cast(Any, BaseException.args).__get__(error, value_type)
    if type(args) is not tuple or len(args) != 1 or type(args[0]) is not str:
        return fallback
    rendered = public_diagnostic_text(
        args[0],
        layout=DiagnosticTextLayout.SINGLE_LINE,
    )
    return rendered or fallback


def _safe_builtin_exception_type_name(value_type: type[object]) -> str | None:
    for safe_type, safe_name in _SAFE_BUILTIN_EXCEPTION_TYPES:
        if value_type is safe_type:
            return safe_name
    return None


def _has_exact_type(value: object, allowed_types: tuple[type[object], ...]) -> bool:
    value_type = type(value)
    return any(value_type is allowed_type for allowed_type in allowed_types)


def _safe_primitive_text(
    value: None | bool | int | float,
    *,
    max_bytes: int,
) -> str | None:
    if max_bytes <= 0:
        return None
    if type(value) is int and estimated_int_text_bytes(value) > max_bytes:
        return None
    try:
        rendered = str(value)
    except ValueError:
        return None
    if len(rendered.encode("utf-8")) > max_bytes:
        return None
    return rendered


def estimated_int_text_bytes(value: int) -> int:
    """Bound decimal rendering size before converting a diagnostic integer to text."""
    if value == 0:
        return 1
    digits = (abs(value).bit_length() * 30_103) // 100_000 + 1
    return digits + int(value < 0)


def _pathlike_text(value: os.PathLike[str] | os.PathLike[bytes]) -> str:
    try:
        path = os.fspath(value)
    except (OSError, TypeError, ValueError):
        return PUBLIC_DIAGNOSTIC_UNSUPPORTED_MARKER
    if type(path) is bytes:
        return path[:PUBLIC_DIAGNOSTIC_MAX_INPUT_BYTES].decode(
            "utf-8",
            errors="replace",
        )
    if type(path) is str:
        return clean.truncate_text(path, PUBLIC_DIAGNOSTIC_MAX_INPUT_BYTES)
    return PUBLIC_DIAGNOSTIC_UNSUPPORTED_MARKER


def _normalized_field_name(value: object) -> str:
    text = clean.ANSI_ESCAPE.sub(
        "",
        clean.truncate_text(_diagnostic_text_input(value), 4096),
    )
    characters = [
        character
        for character in text
        if unicodedata.category(character) not in {"Cc", "Cf", "Cs"}
    ]
    return " ".join("".join(characters).split())


def _diagnostic_field_sensitivity(field_name: str) -> _Field:
    normalized_key = "".join(
        character
        for character in unicodedata.normalize("NFKC", field_name).casefold()
        if character.isalnum()
    )
    if not normalized_key:
        return _Field.PUBLIC
    if clean.SECRET_KEY.fullmatch(field_name) or normalized_key.endswith(
        _NORMALIZED_SECRET_KEY_SUFFIXES
    ):
        return _Field.SECRET
    if identifiers.IDENTITY_KEY.fullmatch(field_name) or _is_normalized_identity_key(
        normalized_key
    ):
        if identifiers.IDENTITY_BY_CONTAINER.search(field_name):
            return _Field.GROUPED_IDENTITIES
        return _Field.IDENTITY
    if (
        _PATH_KEY_PATTERN.fullmatch(field_name)
        or normalized_key in _NORMALIZED_PATH_KEYS
        or normalized_key.endswith(_NORMALIZED_PATH_SUFFIXES)
    ):
        return _Field.PATH
    return _Field.PUBLIC


def _is_normalized_identity_key(value: str) -> bool:
    for prefix in _NORMALIZED_IDENTITY_PREFIXES:
        if not value.startswith(prefix):
            continue
        suffix = value[len(prefix) :]
        if suffix in _NORMALIZED_IDENTITY_SUFFIXES or suffix.startswith("by"):
            return True
    return False


@dataclass
class _ProjectionContext:
    """Global work budget shared by one structured diagnostic projection."""

    disclosure: DiagnosticDisclosure
    remaining_nodes: int = PUBLIC_DIAGNOSTIC_MAX_TOTAL_NODES
    remaining_bytes: int = PUBLIC_DIAGNOSTIC_MAX_OUTPUT_BYTES
    active_container_ids: set[int] = field(default_factory=set)
    seen_container_ids: set[int] = field(default_factory=set)
    exhausted: bool = False

    def reserve_node(self) -> bool:
        if self.remaining_nodes <= 0 or self.remaining_bytes <= 0:
            self.exhausted = True
            return False
        self.remaining_nodes -= 1
        return True

    def bounded_text(self, value: str) -> str:
        if self.remaining_bytes <= 0:
            self.exhausted = True
            return PUBLIC_DIAGNOSTIC_TRUNCATED_MARKER
        bounded = clean.truncate_text(value, self.remaining_bytes)
        used = len(bounded.encode("utf-8", errors="replace"))
        self.remaining_bytes = max(0, self.remaining_bytes - used)
        if bounded != value:
            self.exhausted = True
        return bounded

    def bounded_primitive(self, value: None | bool | int | float) -> Any:
        limit = min(self.remaining_bytes, _MAX_SAFE_PRIMITIVE_TEXT_BYTES)
        rendered = _safe_primitive_text(value, max_bytes=limit)
        if rendered is None:
            self.exhausted = True
            return self.bounded_text(PUBLIC_DIAGNOSTIC_TRUNCATED_MARKER)
        self.remaining_bytes -= len(rendered.encode("utf-8"))
        return value

    def project(self, value: Any, field: _Field) -> Any:
        """Classify each original key once, before formatting its public display."""
        if not self.reserve_node():
            return PUBLIC_DIAGNOSTIC_TRUNCATED_MARKER
        if field is _Field.SECRET:
            return self.bounded_text(REDACTED_SECRET_MARKER)
        if (
            self.disclosure is DiagnosticDisclosure.DETAILED
            and field.identifies_subjects
        ):
            field = _Field.PUBLIC
        if _has_exact_type(value, _SAFE_CONTAINER_TYPES):
            return self._container(value, field)
        if field.identifies_subjects:
            return self._identity(value)
        if _has_exact_type(value, _SAFE_PATH_TYPES):
            value = _pathlike_text(value)
            field = _Field.PATH
        if type(value) is str:
            if self.disclosure is DiagnosticDisclosure.PUBLIC and field is _Field.PATH:
                return self.bounded_text(identifiers.path_reference(value, force=True))
            return self.bounded_text(
                public_diagnostic_text(value, disclosure=self.disclosure)
            )
        if value is None or _has_exact_type(value, _SAFE_PRIMITIVE_TYPES):
            return self.bounded_primitive(value)
        return self.bounded_text(PUBLIC_DIAGNOSTIC_UNSUPPORTED_MARKER)

    def _identity(self, value: Any) -> Any:
        if value is None or type(value) is bool:
            return value
        if type(value) is str and (
            not value.strip()
            or identifiers.is_non_identity_assignment(value)
            or identifiers.is_subject_reference(value)
        ):
            return self.bounded_text(public_diagnostic_text(value))
        if _has_exact_type(value, (str, int, float)):
            return self.bounded_text(_subject_marker(value))
        return self.bounded_text(PUBLIC_DIAGNOSTIC_UNSUPPORTED_MARKER)

    def _container(self, value: Any, field: _Field) -> Any:
        if len(self.active_container_ids) >= PUBLIC_DIAGNOSTIC_MAX_CONTAINER_DEPTH:
            return self.bounded_text(PUBLIC_DIAGNOSTIC_TRUNCATED_MARKER)
        identity = id(value)
        if identity in self.active_container_ids:
            return self.bounded_text(PUBLIC_DIAGNOSTIC_CYCLE_MARKER)
        if identity in self.seen_container_ids:
            return self.bounded_text(PUBLIC_DIAGNOSTIC_SHARED_MARKER)
        self.seen_container_ids.add(identity)
        self.active_container_ids.add(identity)
        try:
            if type(value) is dict:
                return self._mapping(value, field)
            items = []
            for item in islice(value, PUBLIC_DIAGNOSTIC_MAX_CONTAINER_ITEMS):
                items.append(self.project(item, field))
                if self.exhausted:
                    break
            if not self.exhausted and len(items) < len(value):
                omitted = len(value) - len(items)
                items.append(f"{PUBLIC_DIAGNOSTIC_TRUNCATED_MARKER}:{omitted}")
            return items
        finally:
            self.active_container_ids.remove(identity)

    def _display_key(self, key: object, name: str, field: _Field) -> str:
        if self.disclosure is DiagnosticDisclosure.PUBLIC and (
            _has_exact_type(key, _SAFE_PATH_TYPES)
            or (field is not _Field.PUBLIC and ("/" in name or "\\" in name))
        ):
            return identifiers.path_reference(name, force=True)
        if identifiers.IDENTITY_KEY.fullmatch(name):
            # A schema label such as subject_ids_by_run is not a free-text ID.
            return clean.redact_secrets(name)
        return public_diagnostic_text(name, disclosure=self.disclosure)

    def _mapping(self, value: dict[Any, Any], parent: _Field) -> dict[str, Any]:
        projected = {}
        for key, item in islice(
            dict.items(value), PUBLIC_DIAGNOSTIC_MAX_CONTAINER_ITEMS
        ):
            if self.exhausted or not self.reserve_node():
                break
            name = _normalized_field_name(key)
            field = _diagnostic_field_sensitivity(name)
            display = self.bounded_text(self._display_key(key, name, field))
            if self.exhausted:
                if not parent.identifies_subjects:
                    projected[PUBLIC_DIAGNOSTIC_TRUNCATED_ITEMS_KEY] = 1
                break
            # Within subject data only metadata has ordinary value semantics.
            # A grouping such as "subjects_by_run" retains its run keys.
            hide_key = False
            if (
                parent.identifies_subjects
                and name.casefold() not in _IDENTITY_METADATA_KEYS
            ):
                if field.identifies_subjects or _IDENTITY_VALUE_KEY_PATTERN.fullmatch(
                    name
                ):
                    field = _Field.IDENTITY
                else:
                    if field is not _Field.SECRET:
                        field = parent
                    hide_key = parent is _Field.IDENTITY
            result = self.project(item, field)
            if hide_key:
                display = self.bounded_text(_subject_marker(key))
            projected[display] = result
        if not self.exhausted and len(projected) < len(value):
            projected[PUBLIC_DIAGNOSTIC_TRUNCATED_ITEMS_KEY] = len(value) - len(
                projected
            )
        return projected


def _subject_marker(value: object) -> str:
    return identifiers.subject_marker(_diagnostic_text_input(value))


def _fit_serialized_output(value: Any) -> Any:
    serialized = json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    if len(serialized) <= PUBLIC_DIAGNOSTIC_MAX_OUTPUT_BYTES:
        return value
    if type(value) is dict:
        return {PUBLIC_DIAGNOSTIC_TRUNCATED_ITEMS_KEY: 1}
    if type(value) is list:
        return [PUBLIC_DIAGNOSTIC_TRUNCATED_MARKER]
    return PUBLIC_DIAGNOSTIC_TRUNCATED_MARKER
