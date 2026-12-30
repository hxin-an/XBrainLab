"""Structured metadata, unsupported objects and nested exception safety."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from enum import Enum
from pathlib import Path

import pytest

from XBrainLab.backend.utils import public_diagnostics as diagnostics_module
from XBrainLab.backend.utils.public_diagnostics import (
    PUBLIC_DIAGNOSTIC_MAX_OUTPUT_BYTES,
    public_diagnostic_text,
    public_diagnostic_value,
)


class _HostileExceptionMeta(type):
    def __getattribute__(cls, name: str) -> object:
        if name == "__name__":
            raise AssertionError("hostile exception metaclass name access executed")
        return super().__getattribute__(name)


class _HostileDiagnosticError(Exception, metaclass=_HostileExceptionMeta):
    def __str__(self) -> str:
        raise AssertionError("hostile exception string protocol executed")


def test_public_diagnostic_value_redacts_identity_fields_without_losing_structure() -> (
    None
):
    private_path = Path("/srv/eeg/patient-Mary/session.edf")
    value = {
        "subject_id": "Mary Example",
        "participant": "P-0007",
        "source_path": private_path,
        "nested": [{"message": "patient_id=Clinical-42"}],
        "retryable": True,
    }

    redacted = public_diagnostic_value(value)

    assert isinstance(redacted, dict)
    assert redacted["retryable"] is True
    assert redacted["nested"][0]["message"].startswith("patient_id=")
    serialized = repr(redacted)
    for private_value in (
        "Mary Example",
        "P-0007",
        "/srv/eeg",
        "patient-Mary",
        "Clinical-42",
    ):
        assert private_value not in serialized
    assert "[SUBJECT_REF:" in serialized
    assert "[REDACTED_PATH]" in serialized


def test_public_diagnostic_value_redacts_plural_identity_fields_and_keeps_metadata() -> (
    None
):
    value = {
        "subjects": ["S01", "S02"],
        "participant_ids": ("P001", "P002"),
        "patient": {
            "field": "subject",
            "value": "Mary Example",
            "decision": "accepted",
            "required": True,
        },
        "subject_ids": {
            "S03": {"status": "ready"},
            "S04": {"status": "missing"},
        },
    }

    redacted = public_diagnostic_value(value)
    serialized = repr(redacted)

    for private_value in ("S01", "S02", "P001", "P002", "Mary Example", "S03", "S04"):
        assert private_value not in serialized
    assert redacted["patient"]["field"] == "subject"
    assert redacted["patient"]["decision"] == "accepted"
    assert redacted["patient"]["required"] is True
    assert "[SUBJECT_REF:" in serialized
    assert redacted["subject_ids"]


def test_public_diagnostic_value_redacts_extended_identity_fields_and_credentials() -> (
    None
):
    value = {
        "subject_name": "Alice Smith",
        "participant_code": "P-0009",
        "subject_ids_by_run": {
            "run-01": "sub-control",
            "run-02": "sub-patient",
        },
        "AWS_ACCESS_KEY_ID": "AKIAIOSFODNN7EXAMPLE",
    }

    redacted = public_diagnostic_value(value)
    serialized = repr(redacted)

    assert set(redacted) == {
        "subject_name",
        "participant_code",
        "subject_ids_by_run",
        "AWS_ACCESS_KEY_ID",
    }
    for private_value in (
        "Alice Smith",
        "P-0009",
        "sub-control",
        "sub-patient",
        "AKIAIOSFODNN7EXAMPLE",
    ):
        assert private_value not in serialized
    assert redacted["AWS_ACCESS_KEY_ID"] == "[REDACTED_SECRET]"
    assert "[SUBJECT_REF:" in serialized


def test_public_diagnostic_value_preserves_missing_identity_sentinels() -> None:
    redacted = public_diagnostic_value(
        {
            "subject": None,
            "participant_id": "",
            "patient": "Missing",
        }
    )

    assert redacted == {
        "subject": None,
        "participant_id": "",
        "patient": "Missing",
    }


def test_public_diagnostic_value_redacts_bids_participant_rows_and_relative_paths() -> (
    None
):
    value = {
        "participants": [
            {
                "participant_id": "sub-control",
                "display_name": "Mary Example",
                "age": 42,
                "sex": "F",
            }
        ],
        "source_path": "relative/private/Mary Example/session.edf",
    }

    redacted = public_diagnostic_value(value)
    serialized = repr(redacted)

    assert "sub-control" not in serialized
    assert "Mary Example" not in serialized
    assert "relative/private" not in serialized
    assert "session.edf" in serialized
    assert "[SUBJECT_REF:" in serialized
    assert "[REDACTED_PATH]" in serialized
    assert redacted["participants"][0]["age"] == 42
    assert redacted["participants"][0]["sex"] == "F"


def test_structured_identity_rows_fail_closed_for_unknown_fields_and_mapping_keys() -> (
    None
):
    value = {
        "participants": [
            {
                "participant_id": "sub-control",
                "legal_name": "Jane Doe",
                "Jane Doe": "private alias",
                "age": 42,
                "sex": "F",
            }
        ],
        "subjects": {
            "王小明": {
                "alias": "Clinical Identity",
                "status": "ready",
            }
        },
    }

    redacted = public_diagnostic_value(value)
    serialized = repr(redacted)

    for private_value in (
        "Jane Doe",
        "private alias",
        "王小明",
        "Clinical Identity",
        "legal_name",
        "alias",
    ):
        assert private_value not in serialized
    assert redacted["participants"][0]["age"] == 42
    assert redacted["participants"][0]["sex"] == "F"
    assert "[SUBJECT_REF:" in serialized


@pytest.mark.parametrize(
    "basename, private_values",
    [
        ("alice@example.org.edf", ("alice@example.org",)),
        (
            "AWS_SECRET_ACCESS_KEY=topsecret.edf",
            ("AWS_SECRET_ACCESS_KEY", "topsecret"),
        ),
    ],
)
def test_public_path_projection_sanitizes_sensitive_basename(
    basename: str,
    private_values: tuple[str, ...],
) -> None:
    redacted = public_diagnostic_value({"source_path": f"/srv/clinical/{basename}"})[
        "source_path"
    ]

    for private_value in private_values:
        assert private_value not in redacted
    assert "[REDACTED_" in redacted
    assert "[PATH_REF:" in redacted


@pytest.mark.parametrize(
    "forged",
    [
        ("/srv/private/sub-P001/events.tsv [REDACTED_PATH] [PATH_REF:0123456789ab]"),
        ("AWS_SECRET_ACCESS_KEY=topsecret [REDACTED_PATH] [PATH_REF:0123456789ab]"),
    ],
)
def test_public_path_projection_rejects_forged_reference_markers(forged: str) -> None:
    redacted = public_diagnostic_value({"source_path": forged})["source_path"]

    assert forged not in redacted
    assert "/srv/private" not in redacted
    assert "sub-P001" not in redacted
    assert "topsecret" not in redacted
    assert "[REDACTED_PATH]" in redacted
    assert "[PATH_REF:" in redacted


@pytest.mark.parametrize(
    "private_path, private_fragments",
    [
        (
            "/srv/private/%73ub-P001/Jane%20Doe.edf",
            ("%73ub-P001", "sub-P001", "Jane%20Doe", "Jane Doe"),
        ),
        (
            r"C:\private\%4Dary%20Example\patient%2D77.gdf",
            ("%4Dary%20Example", "Mary Example", "patient%2D77", "patient-77"),
        ),
    ],
)
def test_percent_encoded_private_path_projection_is_safe_and_idempotent(
    private_path: str,
    private_fragments: tuple[str, ...],
) -> None:
    first = public_diagnostic_value({"source_path": private_path})
    second = public_diagnostic_value(first)

    assert first == second
    serialized = repr(first)
    for private_fragment in private_fragments:
        assert private_fragment not in serialized
    assert "[REDACTED_PATH]" in serialized
    assert "[PATH_REF:" in serialized


def test_public_diagnostic_projection_is_idempotent() -> None:
    raw_text = (
        "subject_id=Alice; could not read /srv/private/sub-P001/session.edf "
        "with password=secret; retry."
    )
    raw_value = {
        "subject_name": "Alice",
        "source_path": "/srv/private/sub-P001/session.edf",
        "token": "secret",
    }

    first_text = public_diagnostic_text(raw_text)
    first_value = public_diagnostic_value(raw_value)

    assert public_diagnostic_text(first_text) == first_text
    assert public_diagnostic_value(first_value) == first_value


def test_public_diagnostic_normalizes_structured_keys_before_classification() -> None:
    redacted = public_diagnostic_value(
        {
            "pass\x1b[31mword": "correct horse",
            "pass\x00word": "nul secret",
            "pass\tword": "tab secret",
            "pass\u200bword": "zero-width secret",
            "subject_\u200bid": "Mary Example",
            "subject_\x00id": "Alice Example",
            "subject_\tid": "María García",
            "source\x00_path": "relative/private/Mary Example/session.edf",
        }
    )
    serialized = repr(redacted)

    for private_value in (
        "correct horse",
        "nul secret",
        "tab secret",
        "zero-width secret",
        "Mary Example",
        "Alice Example",
        "María García",
        "relative/private",
    ):
        assert private_value not in serialized
    assert "[REDACTED_SECRET]" in serialized
    assert "[SUBJECT_REF:" in serialized
    assert "[REDACTED_PATH]" in serialized


@pytest.mark.parametrize(
    ("field_name", "private_identity"),
    (
        ("client", "Jane Doe"),
        ("clie\u200bnt", "Mary Example"),
        ("client_identity", "Bob Jones"),
        ("client_\u200bidentity", "王小明"),
        ("client_name", "Jane Doe"),
        ("client_\u200bname", "Mary Example"),
        ("客戶", "Bob Jones"),
        ("客\u200b戶", "王小明"),
        ("客户", "Jane Doe"),
        ("客\u200b户", "Mary Example"),
    ),
)
def test_public_diagnostic_value_redacts_client_identity_key_variants(
    field_name: str,
    private_identity: str,
) -> None:
    projected = public_diagnostic_value({field_name: private_identity})
    serialized = json.dumps(projected, ensure_ascii=False)

    assert private_identity not in serialized
    assert "[SUBJECT_REF:" in serialized


def test_public_diagnostic_projection_classifies_normalized_sensitive_keys() -> None:
    private_values = {
        "credential": "credential-secret",
        "cookie": "session=private-cookie",
        "refresh": "private-refresh-token",
        "participant": "Mary Example",
        "subject": "subject-private-uuid",
        "filename": "Mary Example.edf",
        "input": "Clinical Records/Mary Example",
        "recipe": "recipes/Mary Example.json",
    }
    projected = public_diagnostic_value(
        {
            "nested": {
                "Cre-den_tial": private_values["credential"],
                "Cookie": private_values["cookie"],
                "refreshToken": private_values["refresh"],
                "participant_identity": private_values["participant"],
                "subject.UUID": private_values["subject"],
                "fileName": private_values["filename"],
                "inputPath": private_values["input"],
                "recipe_path": private_values["recipe"],
            }
        }
    )
    serialized = json.dumps(projected, ensure_ascii=False)

    assert all(value not in serialized for value in private_values.values())
    assert serialized.count("[REDACTED_SECRET]") >= 3
    assert serialized.count("[SUBJECT_REF:") >= 2
    assert serialized.count("[REDACTED_PATH]") >= 3


def test_safe_exception_type_name_does_not_execute_hostile_metaclass() -> None:
    error = _HostileDiagnosticError("/srv/Clinical Records/Mary Example")

    assert diagnostics_module.safe_exception_type_name(error) == "Exception"
    assert (
        diagnostics_module.public_exception_message(error, fallback="safe failure")
        == "safe failure"
    )
    assert public_diagnostic_text(error) == "[UNSUPPORTED_VALUE]"


def test_public_exception_message_sanitizes_exact_builtin_detail() -> None:
    private_path = "/srv/Clinical Records/Mary Example"

    rendered = diagnostics_module.public_exception_message(
        RuntimeError(f"Could not load {private_path}; retry.")
    )

    assert rendered.startswith("Could not load")
    assert private_path not in rendered
    assert "Mary Example" not in rendered
    assert "[REDACTED_PATH]" in rendered
    assert rendered.endswith("retry.")


def test_public_diagnostic_value_bounds_cycles_and_nested_containers() -> None:
    cyclic: list[object] = []
    cyclic.append(cyclic)
    cyclic_identity: dict[str, object] = {}
    cyclic_identity["patient"] = cyclic_identity
    deeply_nested: object = "subject_id=Deep-Identity"
    for _ in range(64):
        deeply_nested = {"nested": deeply_nested}

    cyclic_projection = public_diagnostic_value(cyclic)
    identity_projection = public_diagnostic_value({"subjects": cyclic_identity})
    nested_projection = public_diagnostic_value(deeply_nested)

    assert cyclic_projection == ["[CYCLE]"]
    assert "[CYCLE]" in repr(identity_projection)
    assert "[TRUNCATED]" in repr(nested_projection)
    assert "Deep-Identity" not in repr(nested_projection)


def test_public_diagnostic_value_bounds_container_cardinality() -> None:
    value = {f"item_{index}": f"subject_id=Private-{index}" for index in range(1_000)}

    projected = public_diagnostic_value(value)
    serialized = repr(projected)

    assert len(projected) <= 257
    assert projected["[TRUNCATED_ITEMS]"] == 744
    assert "Private-999" not in serialized


def test_public_diagnostic_value_bounds_shared_subtrees_globally() -> None:
    shared_leaf = ["subject_id=Private-17"] * 256
    value = [shared_leaf] * 256

    projected = public_diagnostic_value(value)

    assert isinstance(projected, list)
    assert isinstance(projected[0], list)
    assert projected[1:] == ["[SHARED]"] * 255
    assert sum(isinstance(item, list) for item in projected) == 1


def test_public_diagnostic_value_enforces_global_node_and_byte_budgets() -> None:
    value = [
        [f"subject_id=Private-{outer}-{inner}" for inner in range(64)]
        for outer in range(64)
    ]
    byte_heavy = [["x" * 8_192 for _ in range(32)] for _ in range(32)]

    projected = public_diagnostic_value(value)
    byte_projected = public_diagnostic_value(byte_heavy)

    assert _structured_node_count(projected) <= 2_049
    assert "[TRUNCATED]" in repr(projected)
    assert _structured_text_bytes(byte_projected) <= (256 * 1024) + len(b"[TRUNCATED]")
    assert "[TRUNCATED]" in repr(byte_projected)


def test_public_diagnostic_value_bounds_actual_compact_json_bytes_at_exact_cap() -> (
    None
):
    def compact_size(value: object) -> int:
        return len(
            json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )

    empty_envelope_size = compact_size({"a": "", "b": ""})
    text_budget = PUBLIC_DIAGNOSTIC_MAX_OUTPUT_BYTES - empty_envelope_size
    left_size = text_budget // 2
    at_cap = {"a": "x" * left_size, "b": "x" * (text_budget - left_size)}
    over_cap = {"a": at_cap["a"], "b": f"{at_cap['b']}x"}

    projected_at_cap = public_diagnostic_value(at_cap)
    projected_over_cap = public_diagnostic_value(over_cap)

    assert compact_size(projected_at_cap) == PUBLIC_DIAGNOSTIC_MAX_OUTPUT_BYTES
    assert compact_size(projected_over_cap) <= PUBLIC_DIAGNOSTIC_MAX_OUTPUT_BYTES
    assert "[TRUNCATED" in repr(projected_over_cap)


def _structured_node_count(value: object) -> int:
    if isinstance(value, dict):
        return 1 + sum(1 + _structured_node_count(item) for key, item in value.items())
    if isinstance(value, (list, tuple, set)):
        return 1 + sum(_structured_node_count(item) for item in value)
    return 1


def _structured_text_bytes(value: object) -> int:
    if isinstance(value, dict):
        return sum(
            len(str(key).encode("utf-8")) + _structured_text_bytes(item)
            for key, item in value.items()
        )
    if isinstance(value, (list, tuple, set)):
        return sum(_structured_text_bytes(item) for item in value)
    return len(value.encode("utf-8")) if isinstance(value, str) else 0


def test_nested_builtin_exceptions_share_the_diagnostic_limits():
    cyclic = ValueError("private")
    cyclic.args = (cyclic,)
    assert "[CYCLE]" in public_diagnostic_text(cyclic)
    shared = KeyError("subject_id=Private-24; retry.")
    repeated = RuntimeError(shared, shared)
    rendered = public_diagnostic_text(repeated)
    assert "Private-24" not in rendered
    assert rendered.count("KeyError:") == 2
    nested = ValueError("Private-25")
    for _ in range(64):
        nested = ValueError(nested)
    rendered = public_diagnostic_text(nested)
    assert "Private-25" not in rendered
    assert "[TRUNCATED]" in rendered
    branching = RuntimeError("leaf")
    for _ in range(5):
        branching = RuntimeError(*([branching] * 8))
    assert "[TRUNCATED]" in public_diagnostic_text(branching)


@pytest.mark.parametrize(
    ("value", "fragment", "marker"),
    [
        ("open /home/Alice/raw.edf", "Alice", "[REDACTED_PATH]"),
        ("use token=DEMO", "DEMO", "[REDACTED_SECRET]"),
        ("open private@example.org", "private@", "[REDACTED_EMAIL]"),
        ("open \udddd", "\udddd", "open"),
    ],
)
@pytest.mark.parametrize("nested", [False, True])
def test_instruction_in_an_identity_field_still_redacts_private_text(
    value, fragment, marker, nested
):
    payload = {"subjects": {"name": value}} if nested else {"subject": value}
    result = public_diagnostic_value(payload)
    text = result["subjects"]["name"] if nested else result["subject"]
    assert fragment not in text
    assert marker in text


@pytest.mark.parametrize(
    ("key", "value", "marker"),
    [
        (Path("/home/Alice/password"), "Private-99", "[REDACTED_SECRET]"),
        ("/home/Alice/secret_path", "Private-99", "[REDACTED_PATH]"),
        ("subject_by_/home/Alice/name", "Private-99", "[SUBJECT_REF:"),
    ],
)
def test_private_mapping_keys_cannot_disable_value_redaction(key, value, marker):
    projected = public_diagnostic_value({key: value})
    [(public_key, result)] = projected.items()
    assert "Alice" not in public_key
    assert "[REDACTED_PATH]" in public_key
    assert value not in result
    assert marker in result


@pytest.mark.parametrize("field", ["subject", "subjects_by_run"])
def test_explicit_secret_field_inside_subject_metadata_is_always_redacted(field):
    projected = public_diagnostic_value({field: {"password": "open private-value"}})
    assert list(projected[field].values()) == ["[REDACTED_SECRET]"]


def _forbidden(*args, **kwargs):
    raise AssertionError("Diagnostic projection invoked an untrusted protocol")


class _HostileObject:
    __str__ = __repr__ = _forbidden


class _HostileDict(dict):
    items = _forbidden


class _HostileList(list):
    __iter__ = _forbidden


class _HostileSet(set):
    __iter__ = _forbidden


class _HostileTuple(tuple):
    __iter__ = _forbidden


class _HostilePath(os.PathLike):
    __fspath__ = _forbidden


class _HostileInt(int):
    __str__ = __repr__ = _forbidden


class _HostileStr(str):
    __str__ = __bool__ = _forbidden


class _HostileEnum(Enum):
    ITEM = "subject_id=Private-Enum"
    value = property(_forbidden)


class _HostileError(BaseException):
    args = message = property(_forbidden)
    __str__ = _forbidden


class _HostileMapping(Mapping):
    __getitem__ = __iter__ = __len__ = _forbidden


@pytest.mark.parametrize(
    "build",
    [
        _HostileObject,
        lambda: _HostileDict(subject="Private-17"),
        lambda: _HostileList(["subject_id=Private-18"]),
        lambda: _HostileTuple(("subject_id=Private-19",)),
        lambda: _HostileSet({"subject_id=Private-20"}),
        _HostilePath,
        lambda: _HostileInt(7),
        lambda: _HostileStr("/srv/private/sub-P001/session.edf"),
        lambda: _HostileEnum.ITEM,
        lambda: _HostileError("subject_id=Private-Error"),
        _HostileMapping,
    ],
    ids=[
        "object",
        "dict",
        "list",
        "tuple",
        "set",
        "path",
        "int",
        "str",
        "enum",
        "exception",
        "mapping",
    ],
)
def test_untrusted_protocols_are_not_called(build):
    value = build()
    assert public_diagnostic_text(value) == "[UNSUPPORTED_VALUE]"
    for field in ("detail", "path", "subject"):
        projected = public_diagnostic_value({field: value})
        assert projected == {field: "[UNSUPPORTED_VALUE]"}
        assert projected[field] is not value


def test_oversized_integer_is_bounded_before_conversion():
    projected = public_diagnostic_value({"oversized": 1 << (256 * 1024 * 8)})
    assert projected["oversized"] == "[TRUNCATED]"
