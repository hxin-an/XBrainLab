"""Free-text diagnostic redaction, formatting and logging boundaries."""

from __future__ import annotations

import ast
from pathlib import Path
from time import perf_counter
from urllib.parse import unquote

import pytest

from XBrainLab.backend.utils.public_diagnostics import (
    DiagnosticDisclosure,
    DiagnosticTextLayout,
    public_diagnostic_text,
)

PROJECT_ROOT = Path(__file__).resolve().parents[4]
PRODUCT_LOG_ROOTS = (
    PROJECT_ROOT / "XBrainLab/backend",
    PROJECT_ROOT / "XBrainLab/llm",
    PROJECT_ROOT / "XBrainLab/ui",
    PROJECT_ROOT / "scripts/dev",
    PROJECT_ROOT / "scripts/validation",
)
LOGGER_MODULE = PROJECT_ROOT / "XBrainLab/backend/utils/logger.py"
MODEL_CACHE_ROOT = PROJECT_ROOT / "XBrainLab/llm/core/models"
LOG_HANDLER_FACTORIES = frozenset(
    {
        "FileHandler",
        "RotatingFileHandler",
        "LoggerAdapter",
        "StreamHandler",
        "basicConfig",
        "setLogRecordFactory",
        "setLoggerClass",
    }
)
LOG_METHODS = frozenset(
    {"critical", "debug", "error", "exception", "info", "log", "warning"}
)


def test_public_diagnostic_keeps_actionable_basename_and_session_stable_reference() -> (
    None
):
    private_path = "/home/alice/clinical/subject-17/events.tsv"

    first = public_diagnostic_text(
        f"Could not read {private_path}; choose another file."
    )
    second = public_diagnostic_text(f"Retry {private_path}.")
    other = public_diagnostic_text(
        "Could not read /home/alice/clinical/subject-18/events.tsv."
    )

    assert private_path not in first
    assert "/home/alice/clinical" not in first
    assert "subject-17" not in first
    assert "events.tsv" in first
    assert "[REDACTED_PATH]" in first
    assert "Could not read" in first
    assert "choose another file" in first
    assert _path_reference(first) == _path_reference(second)
    assert _path_reference(first) != _path_reference(other)


def test_public_diagnostic_redacts_windows_unc_and_bids_subject_identifiers() -> None:
    private_values = (
        r"C:\Users\Alice\EEG\sub-P001_task-rest.edf",
        r"\\research-nas\patient-share\participant-77\recording.gdf",
    )

    redacted = public_diagnostic_text(
        f"Failed paths: {private_values[0]}, {private_values[1]}; "
        "subject_id=Alice-Smith; BIDS sub-P001."
    )

    for private_value in (*private_values, "Alice-Smith", "sub-P001"):
        assert private_value not in redacted
    assert redacted.count("[REDACTED_PATH]") == 2
    assert "[SUBJECT_REF:" in redacted
    assert ".edf" in redacted
    assert ".gdf" in redacted


def test_public_diagnostic_redacts_unquoted_eeg_path_with_spaces() -> None:
    private_path = "/home/alice/EEG Records/sub-P001/session one.edf"

    redacted = public_diagnostic_text(
        f"Could not import {private_path} because its header is invalid."
    )

    assert private_path not in redacted
    assert "/home/alice" not in redacted
    assert "EEG Records" not in redacted
    assert "Records/" not in redacted
    assert "sub-P001" not in redacted
    assert "session one" not in redacted
    assert ".edf" in redacted
    assert "[REDACTED_PATH]" in redacted
    assert "[PATH_REF:" in redacted
    assert "because its header is invalid" in redacted


@pytest.mark.parametrize(
    ("private_uri", "expected_quote"),
    (
        (
            "file://clinical-nas/EEG Archive/Mary%20Example/session.edf",
            "",
        ),
        (
            '"file://clinical-nas/EEG Archive/Mary Example/session.edf"',
            '"',
        ),
        (
            "'file://clinical-nas/EEG%20Archive/Mary%20Example/session.edf'",
            "'",
        ),
    ),
)
def test_public_diagnostic_redacts_remote_file_uri_as_one_private_value(
    private_uri: str,
    expected_quote: str,
) -> None:
    rendered = public_diagnostic_text(private_uri)

    for private_fragment in (
        "file://",
        "clinical-nas",
        "EEG Archive",
        "EEG%20Archive",
        "Mary Example",
        "Mary%20Example",
    ):
        assert private_fragment not in rendered
    assert "session.edf" in rendered
    assert rendered.count("[REDACTED_PATH]") == 1
    assert rendered.count("[PATH_REF:") == 1
    assert rendered.startswith(expected_quote)
    assert rendered.endswith(expected_quote)
    assert public_diagnostic_text(rendered) == rendered


def test_public_diagnostic_preserves_public_uri_and_local_path_controls() -> None:
    public_uri = "https://docs.example.org/eeg/import-guide"

    assert public_diagnostic_text(public_uri) == public_uri
    assert public_diagnostic_text("/reset") == "/reset"
    local_file = public_diagnostic_text("file:///tmp/events.tsv")
    assert local_file.startswith("events.tsv [REDACTED_PATH]")
    assert "file://" not in local_file
    assert "/tmp" not in local_file


@pytest.mark.parametrize(
    "private_path",
    (
        "/srv/Clinical/Mary Example because archived",
        r"C:\Clinical\Mary Example because archived",
        r"\\research-nas\Clinical\Mary Example because archived",
    ),
)
def test_public_diagnostic_does_not_treat_prose_words_inside_paths_as_boundaries(
    private_path: str,
) -> None:
    rendered = public_diagnostic_text(
        f"Could not import {private_path} because its header is invalid."
    )

    assert private_path not in rendered
    assert "Clinical because archived" not in rendered
    assert "Mary Example" not in rendered
    assert "[REDACTED_PATH]" in rendered
    assert rendered.endswith(" because its header is invalid.")


@pytest.mark.parametrize("depth", [1, 2, 3])
@pytest.mark.parametrize(
    ("value", "private_fragments", "expected_marker"),
    [
        (
            "%2Fsrv%2Fclinical%2FMary%20Example%2Fsession.edf",
            ("/srv/clinical", "Mary Example"),
            "[REDACTED_PATH]",
        ),
        (
            "%2Fsrv%2Fclinical%2Fsub-P001%2Fsession.edf",
            ("/srv/clinical", "sub-P001"),
            "[REDACTED_PATH]",
        ),
        ("subject_id%3DMary%20Example", ("Mary Example",), "[SUBJECT_REF:"),
        ("subject%5Fid%3DMary%20Example", ("Mary Example",), "[SUBJECT_REF:"),
        ("api%5Fkey%3Ds3cr3tvalue", ("s3cr3tvalue",), "[REDACTED_SECRET]"),
        ("pass%00word%3Dnul-secret", ("nul-secret",), "[REDACTED_SECRET]"),
        ("alice%40clinical.example", ("alice@clinical.example",), "[REDACTED_EMAIL]"),
    ],
)
def test_percent_encoded_sensitive_text_fails_closed(
    value, private_fragments, expected_marker, depth
):
    encoded = value.replace("%", "%" + "25" * (depth - 1))
    _assert_encoded_redaction(encoded, private_fragments, expected_marker)


@pytest.mark.parametrize(
    ("encoded", "private_fragments", "expected_marker"),
    [
        (
            "api%5Fkey=correct horse battery staple",
            ("correct", "horse", "battery", "staple"),
            "[REDACTED_SECRET]",
        ),
        (
            "subject%5Fid=Mary Example",
            ("Mary Example",),
            "[SUBJECT_REF:",
        ),
        (
            "-----BEGIN%20PRIVATE%20KEY-----%0Aprivate-material"
            "%0A-----END%20PRIVATE%20KEY-----",
            ("private-material", "BEGIN PRIVATE KEY", "END PRIVATE KEY"),
            "[REDACTED_SECRET]",
        ),
        (
            "api%" + ("25" * 512) + "5Fkey=deep private secret",
            ("deep", "private", "secret"),
            "[REDACTED_SECRET]",
        ),
    ],
)
def test_partial_or_deep_encoding_fails_closed(
    encoded, private_fragments, expected_marker
):
    _assert_encoded_redaction(encoded, private_fragments, expected_marker)


def _assert_encoded_redaction(encoded, private_fragments, expected_marker):
    rendered = public_diagnostic_text(f"Diagnostic: {encoded}")

    assert encoded not in rendered
    decoded_twice = unquote(unquote(encoded))
    for private_fragment in private_fragments:
        assert private_fragment not in rendered
    assert decoded_twice not in rendered
    assert expected_marker in rendered
    assert public_diagnostic_text(rendered) == rendered


def test_percent_encoded_non_sensitive_status_is_preserved() -> None:
    messages = (
        "Import status%3Dok; continue.",
        "Import status%25253Dok; continue.",
        "Import status%5Fcode=ok; continue.",
        "Import status%" + ("25" * 512) + "5Fcode=ok; continue.",
    )

    assert [public_diagnostic_text(message) for message in messages] == list(messages)


@pytest.mark.parametrize(
    ("private_path", "private_fragments"),
    [
        (
            "users/Alice/eeg/session.edf",
            ("users/Alice",),
        ),
        (
            "eeg_data/file.gdf",
            ("eeg_data", "file.gdf"),
        ),
        (
            "/home/alice/Clinical Records/Mary Example.",
            ("/home/alice", "Clinical Records", "Mary Example"),
        ),
        (
            r"C:\Users\Alice\Clinical Records\Mary Example.",
            (r"C:\Users\Alice", "Clinical Records", "Mary Example"),
        ),
    ],
)
def test_relative_and_sentence_final_private_paths_fail_closed(
    private_path: str,
    private_fragments: tuple[str, ...],
) -> None:
    rendered = public_diagnostic_text(f"Could not open {private_path}")

    for private_fragment in private_fragments:
        assert private_fragment not in rendered
    assert "[REDACTED_PATH]" in rendered
    assert public_diagnostic_text(rendered) == rendered


def test_public_diagnostic_redacts_common_secret_forms_and_multiword_values() -> None:
    raw = (
        "AWS_SECRET_ACCESS_KEY=aws-secret-value; "
        "Authorization: Basic dXNlcjpwYXNz; "
        "password=correct horse battery staple; retry after updating credentials."
    )

    redacted = public_diagnostic_text(raw)

    for private_value in (
        "aws-secret-value",
        "dXNlcjpwYXNz",
        "correct",
        "horse",
        "battery",
        "staple",
    ):
        assert private_value not in redacted
    assert redacted.count("[REDACTED_SECRET]") == 3
    assert "retry after updating credentials." in redacted


@pytest.mark.parametrize(
    "raw, private_values, preserved",
    [
        (
            "password=\ncorrect horse battery staple\nRetry after review.",
            ("correct", "horse", "battery", "staple"),
            "Retry after review.",
        ),
        (
            "private_key:\n  first-private-line\n  second-private-line\nContinue.",
            ("first-private-line", "second-private-line"),
            "Continue.",
        ),
        (
            "-----BEGIN PRIVATE KEY-----\nprivate-material\n"
            "-----END PRIVATE KEY-----\nContinue.",
            ("private-material", "BEGIN PRIVATE KEY", "END PRIVATE KEY"),
            "Continue.",
        ),
        (
            "-----BEGIN RSA PRIVATE KEY-----\nrsa-private-material\n"
            "-----END RSA PRIVATE KEY-----",
            ("rsa-private-material", "BEGIN RSA PRIVATE KEY", "END RSA PRIVATE KEY"),
            "",
        ),
    ],
)
def test_public_diagnostic_redacts_multiline_assignments_and_private_key_blocks(
    raw: str,
    private_values: tuple[str, ...],
    preserved: str,
) -> None:
    redacted = public_diagnostic_text(raw)

    for private_value in private_values:
        assert private_value not in redacted
    assert "[REDACTED_SECRET]" in redacted
    assert preserved in redacted
    assert public_diagnostic_text(redacted) == redacted


def test_public_diagnostic_redacts_url_digest_and_aws_credentials() -> None:
    raw = (
        "Fetch https://alice:supersecret@example.org/model; "
        'Authorization: Digest username="alice", realm="private", '
        'response="deadbeef"; AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE.'
    )

    redacted = public_diagnostic_text(raw)

    for private_value in (
        "alice:supersecret",
        'username="alice"',
        'realm="private"',
        'response="deadbeef"',
        "AKIAIOSFODNN7EXAMPLE",
    ):
        assert private_value not in redacted
    assert "https://" in redacted
    assert "example.org/model" in redacted
    assert redacted.count("[REDACTED_SECRET]") >= 3


def test_public_diagnostic_redacts_generic_uri_and_aws_signature_credentials() -> None:
    raw = (
        "Fetch ftp://alice:supersecret@127.0.0.1/model; "
        "request https://example.org/object?"
        "X-Amz-Credential=AKIAIOSFODNN7EXAMPLE%2Fdate"
        "&X-Amz-Signature=deadbeef; "
        "Authorization: AWS4-HMAC-SHA256 "
        "Credential=AKIAIOSFODNN7EXAMPLE/date, "
        "SignedHeaders=host, Signature=cafebabe."
    )

    redacted = public_diagnostic_text(raw)

    for private_value in (
        "alice:supersecret",
        "AKIAIOSFODNN7EXAMPLE",
        "deadbeef",
        "cafebabe",
    ):
        assert private_value not in redacted
    assert "ftp://" not in redacted
    assert "127.0.0.1/model" not in redacted
    assert "[REDACTED_PATH]" in redacted
    assert redacted.count("[REDACTED_SECRET]") >= 3


@pytest.mark.parametrize(
    "instruction",
    [
        "Retry with another account.",
        "retry with another account.",
        "2 attempts remain.",
        "請重新登入。",
    ],
)
def test_public_diagnostic_secret_assignment_preserves_any_next_sentence(
    instruction: str,
) -> None:
    redacted = public_diagnostic_text(
        f"password=correct horse battery staple. {instruction}"
    )
    for word in ("correct", "horse", "battery", "staple"):
        assert word not in redacted
    assert instruction in redacted


@pytest.mark.parametrize(
    "identity",
    [
        "María García",
        "Mary Example",
        "王小明",
        "Mary van Example",
        "Mary Anne van Example",
        "alice.smith",
        "García, María",
    ],
)
def test_public_diagnostic_redacts_unquoted_identities(
    identity: str,
) -> None:
    redacted = public_diagnostic_text(
        f"Import failed for subject_id={identity}; retry after review."
    )
    for name in identity.split():
        assert name not in redacted
    assert identity not in redacted
    assert "subject_id=[SUBJECT_REF:" in redacted
    assert "; retry after review." in redacted


@pytest.mark.parametrize(
    ("assignment", "private_values", "action"),
    [
        (
            "subject_name=Mary Example ",
            ("Mary Example",),
            "failed validation. Choose another file.",
        ),
        ("participant_code=P001", ("P001",), "; retry after review."),
        ("subject_ids=P001,P002", ("P001", "P002"), ", retry after review."),
        ("Subject ID: Mary Example", ("Mary Example",), "; continue."),
        ("BIDS participant sub-control ", ("sub-control",), "failed validation."),
        ('subject_name="Mary O\'Connor"', ("Mary", "O'Connor"), "; retry."),
        ('subject_name="Mary \\"M\\" Example"', ("Mary", "Example"), "; retry."),
        ("subject_name=Mary A. Smith", ("Mary", "Smith"), "; retry."),
        ("participant_name=Dr. María García", ("María", "García"), "; choose another."),
        ("subjects=S01,S02", ("S01", "S02"), "; retry."),
        ("participants=P001,P002", ("P001", "P002"), "; retry."),
        ("subject_id=Alice. participant_id=Bob", ("Alice", "Bob"), "; retry."),
    ],
)
def test_public_diagnostic_redacts_extended_text_identity_without_losing_action(
    assignment, private_values, action
):
    redacted = public_diagnostic_text(assignment + action)
    for private_value in private_values:
        assert private_value not in redacted
    assert "[SUBJECT_REF:" in redacted
    assert action in redacted


@pytest.mark.parametrize(
    ("prefix", "identity", "status"),
    [
        ("Subject ", "Jane Doe", " failed preprocessing. Retry after review."),
        ("受試者", "王小明", "前處理失敗。請檢查資料。"),
        ("受试者", "张伟", "预处理失败。请检查数据。"),
        ("Subject ", "José Álvarez", " completed preprocessing."),
        ("Participant ", "Zoë François", " was accepted."),
        ("Patient ", "王小明", " loaded successfully."),
        ("參與者", "陳小明", "已完成匯入。"),
        ("subject_name=", "王小明", "\uff0c請重新選擇。"),
        ("subject_id=", "Alice", " is invalid. Choose another file."),
        ("participant_id=", "P001", " is missing. Retry."),
        ("Error for patient ", "Mary Example", " at preprocessing."),
        (
            "Import failed for subject ",
            "Alice Smith",
            " because the header is invalid.",
        ),
        ("Review participant ", "Jane Doe", " in the validation report."),
        ("受試者", "王小明", "在前處理時發生錯誤。"),
        ("患者", "陳大文", "因為匯入失敗\uff0c請檢查來源。"),
        ("參與者", "林小華", "於驗證階段被拒絕。"),
        ("Import failed for subject ", "Jane Doe", " during validation."),
        ("Import failed for client ", "Mary Example", " during validation."),
        ("Import failed for patient ", "Bob Jones", " during validation."),
        ("Import failed for subject ", "王小明", " during validation."),
        ("Client ", "Jane Doe", " failed validation. Retry."),
        ("Clie\u200bnt ", "Mary Example", " was rejected. Retry."),
        ("client_identity=", "Bob Jones", "; retry."),
        ("client_\u200bname=", "Jane Doe", "; retry."),
        ("客戶", "王小明", "從匯入畫面載入成功。"),
        ("客\u200b戶", "王小明", "從\u200b匯入畫面載入成功。"),
        ("客户", "王小明", "从导入画面加载成功。"),
        ("客\u200b户", "王小明", "从\u200b导入画面加载成功。"),
        ("Patient ", "maría garcía", " encountered an import error."),
        ("患者", "王小明", "發生匯入錯誤\uff0c請重試。"),
        ("Could not load subject ", "Jane Doe", ""),
        ("Failed to import participant ", "Mary Example", ""),
        ("Training failed for patient ", "Bob Jones", ""),
        ("無法匯入受試者", "王小明", ""),
        ("受試者", "王小明", "無法完成前處理"),
    ],
)
def test_public_diagnostic_redacts_labeled_identities_in_context(
    prefix: str, identity: str, status: str
) -> None:
    redacted = public_diagnostic_text(prefix + identity + status)
    assert identity not in redacted
    assert "[SUBJECT_REF:" in redacted
    preserved = status or prefix.rstrip()
    assert preserved.replace("\u200b", "") in redacted


def test_public_diagnostic_redacts_lowercase_bids_identifier_in_filename() -> None:
    redacted = public_diagnostic_text("Could not read sub-control.edf.")

    assert "sub-control" not in redacted
    assert "sub-[SUBJECT_REF:" in redacted
    assert ".edf" in redacted


@pytest.mark.parametrize(
    ("raw", "private_value"),
    [
        ("AWS_SECRET_ACCESS\u200b_KEY=topsecret; retry.", "topsecret"),
        ("pass\x1b[31mword=topsecret; retry.", "topsecret"),
        ("pass\x00word=topsecret; retry.", "topsecret"),
        ("pass\tword=topsecret; retry.", "topsecret"),
        ("subject_\u200bid=Mary Example; retry.", "Mary Example"),
        ("subject_\x00id=Mary Example; retry.", "Mary Example"),
        (
            'Dige\x00st username="alice", realm="private", response="deadbeef". Retry.',
            "deadbeef",
        ),
        (
            "AWS4-HMAC-\t256 Credential=AKIAIOSFODNN7EXAMPLE/date, "
            "SignedHeaders=host, Signature=deadbeef. Retry.",
            "AKIAIOSFODNN7EXAMPLE",
        ),
    ],
)
def test_public_diagnostic_normalizes_evasive_controls_before_redaction(
    raw: str,
    private_value: str,
) -> None:
    redacted = public_diagnostic_text(raw)

    assert private_value not in redacted
    assert public_diagnostic_text(redacted) == redacted


@pytest.mark.parametrize(
    "message",
    [
        'Digest username="alice", realm="private", response="deadbeef". Retry.',
        (
            "AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/date, "
            "SignedHeaders=host, Signature=deadbeef. Retry."
        ),
    ],
)
def test_public_diagnostic_redacts_bare_auth_credentials(message: str) -> None:
    redacted = public_diagnostic_text(message)

    for private_value in ("alice", "private", "deadbeef", "AKIAIOSFODNN7EXAMPLE"):
        assert private_value not in redacted
    assert "Retry." in redacted
    assert "]]" not in redacted


@pytest.mark.parametrize(
    ("message", "preserved"),
    [
        (
            "subject_name=Mary Select Example; retry.",
            "; retry.",
        ),
        (
            "subject_id=P001 retry-secret; choose another file.",
            "; choose another file.",
        ),
        (
            "subject_name=Mary Example was rejected. Choose another file.",
            "was rejected. Choose another file.",
        ),
        (
            "subject_id=Alice loaded successfully.",
            "loaded successfully.",
        ),
        (
            "subject_name=王小明。請重新選擇。",
            "。請重新選擇。",
        ),
    ],
)
def test_public_diagnostic_redacts_identity_without_dropping_status_or_instruction(
    message: str,
    preserved: str,
) -> None:
    redacted = public_diagnostic_text(message)

    assert "[SUBJECT_REF:" in redacted
    assert preserved in redacted
    assert "Mary Select Example" not in redacted
    assert "P001 retry-secret" not in redacted
    assert "Mary Example" not in redacted
    assert "Alice loaded" not in redacted
    assert "王小明" not in redacted


@pytest.mark.parametrize(
    "message",
    [
        f"subject_id={'A' * 300}; retry.",
        f'subject_name="{"Mary Example " * 20}"; retry.',
    ],
)
def test_public_diagnostic_redacts_oversized_identity_values(message: str) -> None:
    redacted = public_diagnostic_text(message)

    assert "Mary Example" not in redacted
    assert "A" * 100 not in redacted
    assert "[SUBJECT_REF:" in redacted
    assert "; retry." in redacted


def test_public_diagnostic_preserves_empty_identity_assignment_action() -> None:
    message = "subject_id=. Retry."

    assert public_diagnostic_text(message) == message


@pytest.mark.parametrize(
    ("private_path", "private_fragments"),
    [
        (
            "/home/alice/Clinical Records/Mary Example/config.ini",
            ("/home/alice", "Clinical Records", "Mary Example"),
        ),
        (
            r"C:\Users\Alice\Clinical Records\Mary Example\config.ini",
            (r"C:\Users\Alice", "Clinical Records", "Mary Example"),
        ),
        (
            "relative/private/Mary Example/session.edf",
            ("relative/private", "Mary Example"),
        ),
        (
            "/home/alice/Clinical Records/Mary Example",
            ("/home/alice", "Clinical Records", "Mary Example"),
        ),
        (
            "/home/alice/Clinical Records/Mary.Example",
            ("/home/alice", "Clinical Records", "Mary.Example"),
        ),
    ],
)
def test_public_diagnostic_redacts_private_paths_with_spaces_and_relative_paths(
    private_path: str,
    private_fragments: tuple[str, ...],
) -> None:
    redacted = public_diagnostic_text(
        f"Could not open {private_path}; choose another file."
    )

    for private_fragment in private_fragments:
        assert private_fragment not in redacted
    assert "[REDACTED_PATH]" in redacted
    assert "choose another file." in redacted


@pytest.mark.parametrize(
    "private_path",
    (
        "/home/alice/Clinical Records/Mary Example",
        r"C:\Users\Alice\Patient Records\Mary Example",
        r"\\clinical-nas\EEG Archive\Mary Example",
    ),
)
@pytest.mark.parametrize("line_ending", ("\n", "\r\n"))
def test_public_diagnostic_redacts_spaced_directory_before_line_boundary(
    private_path: str,
    line_ending: str,
) -> None:
    rendered = public_diagnostic_text(
        f"Selected source: {private_path}{line_ending}Review the import preview."
    )

    assert private_path not in rendered
    assert "Mary Example" not in rendered
    assert "[REDACTED_PATH]" in rendered
    assert rendered.endswith("\nReview the import preview.")


@pytest.mark.parametrize(
    ("suffix", "preserved"),
    (
        (". Review the import preview.", ". Review the import preview."),
        ("! Retry with a smaller scope.", "! Retry with a smaller scope."),
    ),
)
def test_public_diagnostic_preserves_prose_after_spaced_private_directory(
    suffix: str,
    preserved: str,
) -> None:
    private_path = "/home/alice/Clinical Records/Mary Example"

    rendered = public_diagnostic_text(f"Selected source: {private_path}{suffix}")

    assert private_path not in rendered
    assert "Mary Example" not in rendered
    assert "[REDACTED_PATH]" in rendered
    assert rendered.endswith(preserved)


@pytest.mark.parametrize("line_ending", ("", "\n", "\r\n"))
def test_public_diagnostic_preserves_recovery_clause_after_spaced_path(
    line_ending: str,
) -> None:
    private_path = "/home/alice/Clinical Records/Mary Example"

    rendered = public_diagnostic_text(
        f"Path {private_path} because import failed.{line_ending}Retry after review."
    )

    assert private_path not in rendered
    assert "Clinical Records" not in rendered
    assert "Mary Example" not in rendered
    assert "[REDACTED_PATH]" in rendered
    assert " because import failed." in rendered
    assert rendered.endswith("Retry after review.")
    assert "\r" not in rendered
    assert ("\n" in rendered) is bool(line_ending)


@pytest.mark.parametrize(
    "message",
    [
        "Retry command with --password topsecret and continue.",
        "AWS_SECRET_ACCESS_KEY topsecret; retry.",
    ],
)
def test_public_diagnostic_redacts_space_separated_cli_and_env_secrets(
    message: str,
) -> None:
    redacted = public_diagnostic_text(message)

    assert "topsecret" not in redacted
    assert "[REDACTED_SECRET]" in redacted
    assert "Retry" in redacted or "retry" in redacted


def test_quoted_identity_projection_is_idempotent() -> None:
    first = public_diagnostic_text('subject_name="Mary Example"; retry.')
    second = public_diagnostic_text(first)
    third = public_diagnostic_text(second)

    assert "Mary Example" not in first
    assert first == second == third


@pytest.mark.parametrize(
    "message",
    [
        "Compare sub-band, sub-threshold, sub-sampling, sub-second, sub-sample, "
        "sub-harmonic, sub-Gaussian, sub-Nyquist, and sub-1Hz features with "
        "subject-matched, participant-facing, and patient-reported outcomes.",
        "Compute a SHA-256 digest for the BIDS file before validation.",
        "Use subject-specific and subject-independent validation. "
        "Compare participant-level and patient-centered summaries. "
        "Ask the subject-matter expert. Subject: Missing. Subject: not set.",
        "https://docs.example.test/product/guide",
        "https://docs.example.test/product/guide.json",
        "https://docs-example.test/product/guide.json",
        "https://docs.example-test/product/guide.json",
        "Digest alpha=8, beta=13 frequency-band results before review.",
        "Digest value=SHA256(data), then compare the BIDS manifest.",
        "PASSWORD requirements are missing.",
        "TOKEN count is 5.",
        "Subject ID mapping was rejected by the schema.",
        "Subject ID confidence was rejected as a feature.",
        "Subject ID mapping was accepted by the schema.",
        "Participant workflow completed validation.",
        "Patient record loaded successfully.",
        "Patient data in the import wizard remains available.",
        "Subject mapping because the schema is strict.",
        "Participant workflow at the validation stage is ready.",
        "\u53c3\u8207\u8005\u8cc7\u6599\u5df2\u5b8c\u6210\u532f\u5165\u3002",
        "患者資料在匯入精靈中仍然可用。",
        "受試者對映因為結構限制而被停用。",
        "EEG label subject-id-independent remains available.",
        "Use basic alpha-band normalization",
        "Subject: press the left button",
        "/reset",
        "Researcher Jane Doe failed preprocessing.",
    ],
)
def test_public_diagnostic_preserves_non_sensitive_domain_text(
    message: str,
) -> None:
    assert public_diagnostic_text(message) == message


def test_public_diagnostic_preserves_lines_but_removes_other_controls() -> None:
    raw = "Import failed\r\nFORGED ERROR\t\x00subject_id=Alice\u202e.gdf"

    redacted = public_diagnostic_text(raw)

    assert "Import failed" in redacted
    assert "FORGED ERROR" in redacted
    assert "Alice" not in redacted
    assert all(character == "\n" or ord(character) >= 32 for character in redacted)
    assert "\u202e" not in redacted
    assert "\t" not in redacted
    assert "\x00" not in redacted
    assert "\n" in redacted
    assert "\r" not in redacted


def test_single_line_diagnostic_layout_blocks_log_injection() -> None:
    redacted = public_diagnostic_text(
        "Import failed\r\nFORGED\tERROR",
        layout=DiagnosticTextLayout.SINGLE_LINE,
    )

    assert redacted == "Import failed FORGED ERROR"


def test_detailed_diagnostics_are_explicit_and_still_log_injection_safe() -> None:
    private = "/srv/private/sub-P001/session.edf subject_id=Alice"

    detailed = public_diagnostic_text(
        f"{private}\r\nFORGED",
        disclosure=DiagnosticDisclosure.DETAILED,
        layout=DiagnosticTextLayout.SINGLE_LINE,
    )

    assert private in detailed
    assert "FORGED" in detailed
    assert "\n" not in detailed
    assert "\r" not in detailed


@pytest.mark.parametrize(
    "email",
    (
        "josé@exämple.test",
        "δοκιμή@παράδειγμα.δοκιμή",
        "mary@xn--exmple-cua.test",
        "mary@example.xn--p1ai",
        '"Mary Example"@example.com',
        "user@[192.168.10.25]",
    ),
)
def test_public_diagnostic_redacts_email_identities(email: str) -> None:
    rendered = public_diagnostic_text(f"Contact {email} after import review.")

    assert email not in rendered
    assert "Mary Example" not in rendered
    assert "[REDACTED_EMAIL]" in rendered
    assert rendered.endswith(" after import review.")


def test_public_diagnostic_redacts_natural_subject_id_rejection() -> None:
    rendered = public_diagnostic_text(
        "Subject ID Mary Example was rejected. Retry after review."
    )

    assert "Mary Example" not in rendered
    assert "Subject ID [SUBJECT_REF:" in rendered
    assert rendered.endswith(" was rejected. Retry after review.")


def test_public_diagnostic_redacts_delimited_labeled_identities() -> None:
    message = (
        "Import failed for subject Jane Doe; client Mary Example; "
        "patient Bob Jones; subject 王小明. Retry."
    )

    rendered = public_diagnostic_text(message)

    for private_identity in ("Jane Doe", "Mary Example", "Bob Jones", "王小明"):
        assert private_identity not in rendered
    assert rendered.count("[SUBJECT_REF:") == 4
    assert rendered.endswith(". Retry.")


@pytest.mark.parametrize(
    ("message", "private_identity"),
    [
        (
            "Failed to read /home/alice/Clinical Records/Jane Doe/session 01/"
            "eeg data.edf for subject Jane Doe",
            "Jane Doe",
        ),
        (
            r"Could not read C:\Users\Mary Example\EEG Studies\session 01"
            r"\recording data.gdf for client Mary Example",
            "Mary Example",
        ),
        (
            r"Could not read \\lab-server\Clinical Share\Bob Jones\session 01"
            r"\events data.tsv for patient Bob Jones",
            "Bob Jones",
        ),
        (
            "Could not read /srv/Clinical Records/王小明/session 01/"
            "events data.tsv for subject 王小明",
            "王小明",
        ),
        (
            "Could not load subject Jane Doe from "
            "/home/alice/Clinical Records/Mary Example/A01.edf",
            "Jane Doe",
        ),
        (
            "Failed to import participant Mary Example from "
            "sftp://alice:secret@private.example/Clinical Records/"
            "Mary Example.edf",
            "Mary Example",
        ),
        (
            "載入受試者王小明失敗：C:\\Users\\王小明\\EEG Data\\A01.gdf",  # noqa: RUF001
            "王小明",
        ),
        (
            "訓練病患王小明失敗\uff0c來源 ftp://user:pass@host/private/王小明.edf",
            "王小明",
        ),
    ],
)
def test_public_diagnostic_redacts_labeled_identity_and_private_source(
    message: str, private_identity: str
) -> None:
    rendered = public_diagnostic_text(message)
    assert private_identity not in rendered
    assert "[REDACTED_PATH]" in rendered
    assert "[SUBJECT_REF:" in rendered


def test_public_diagnostic_sanitizer_is_bounded_near_linear() -> None:
    elapsed: list[float] = []
    for size in (32 * 1024, 128 * 1024):
        adversarial = ("subject:" + ("a." * size))[:size]
        started = perf_counter()
        rendered = public_diagnostic_text(adversarial)
        elapsed.append(perf_counter() - started)
        assert rendered

    assert elapsed[0] < 3.0
    assert elapsed[1] < 12.0
    assert elapsed[1] <= (elapsed[0] * 6) + 1.0


def test_deep_percent_encoding_is_bounded_and_preserves_non_sensitive_text() -> None:
    message = "status%" + ("25" * 60_000) + "5Fcode=ok"

    started = perf_counter()
    rendered = public_diagnostic_text(message)
    elapsed = perf_counter() - started

    assert rendered == message
    assert elapsed < 12.0


def test_public_diagnostic_output_expansion_has_a_global_byte_bound() -> None:
    private_path = "/srv/private/sub-P001/a.edf"
    message = " ".join(private_path for _ in range(4_000))

    rendered = public_diagnostic_text(message)

    assert private_path not in rendered
    assert len(rendered.encode("utf-8")) <= 128 * 1024
    assert "[TRUNCATED]" in rendered
    assert public_diagnostic_text(rendered) == rendered


@pytest.mark.parametrize("scheme", ["file", "sftp", "smb", "ftp", ""])
def test_public_diagnostic_atomically_redacts_private_directories(scheme):
    authority = f"{scheme}://research-nas/" if scheme else ""
    private_uri = f"{authority}Clinical Records/Mary Example"
    rendered = public_diagnostic_text(
        f"Import failed for {private_uri}; choose another source."
    )

    assert private_uri not in rendered
    assert "research-nas" not in rendered
    assert "Clinical Records" not in rendered
    assert "Mary Example" not in rendered
    assert "[REDACTED_PATH]" in rendered
    assert "Import failed for" in rendered
    assert "choose another source" in rendered


@pytest.mark.parametrize(
    "private_path",
    (
        "/srv/Clinical Records/Mary Example's session.edf",
        '/srv/Clinical Records/Mary \\"Example\\"/session.edf',
    ),
)
def test_public_diagnostic_redacts_quoted_paths_with_embedded_quotes(
    private_path: str,
) -> None:
    rendered = public_diagnostic_text(
        f"Could not open '{private_path}' because retry is available."
    )

    assert private_path not in rendered
    assert "/srv" not in rendered
    assert "Clinical Records" not in rendered
    assert "Mary" not in rendered
    assert "Example" not in rendered
    assert "[REDACTED_PATH]" in rendered
    assert "because retry is available" in rendered


def test_product_code_cannot_install_a_log_handler_outside_central_logger() -> None:
    findings: list[tuple[str, int, str]] = []
    for root in PRODUCT_LOG_ROOTS:
        for path in root.rglob("*.py"):
            if path == LOGGER_MODULE or path.is_relative_to(MODEL_CACHE_ROOT):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            relative_path = path.relative_to(PROJECT_ROOT).as_posix()
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    method = node.func.attr
                    if method in LOG_HANDLER_FACTORIES:
                        findings.append((relative_path, node.lineno, method))
                    if method in LOG_METHODS and any(
                        keyword.arg == "extra" for keyword in node.keywords
                    ):
                        findings.append((relative_path, node.lineno, "logging extra"))
                if isinstance(
                    node, (ast.Assign, ast.AnnAssign)
                ) and _is_false_propagate_assignment(node):
                    findings.append((relative_path, node.lineno, "propagate=False"))

    assert findings == []


def test_assistant_redaction_delegates_to_backend_public_diagnostic_boundary() -> None:
    source = (PROJECT_ROOT / "XBrainLab/llm/tools/result_contract.py").read_text(
        encoding="utf-8"
    )

    assert "XBrainLab.backend.utils.public_diagnostics" in source
    assert "_POSIX_PATH_PATTERN" not in source
    assert "_WINDOWS_PATH_PATTERN" not in source


def _path_reference(value: str) -> str:
    marker = "[PATH_REF:"
    start = value.index(marker)
    return value[start : value.index("]", start) + 1]


def _is_false_propagate_assignment(node: ast.Assign | ast.AnnAssign) -> bool:
    value = node.value
    if not isinstance(value, ast.Constant) or value.value is not False:
        return False
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    return any(
        isinstance(target, ast.Attribute) and target.attr == "propagate"
        for target in targets
    )
