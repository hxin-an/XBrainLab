"""Resource warnings and command-scoped confirmation."""

from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from tests.unit.backend.application.discovery_commands import (
    run_discovery,
)
from tests.unit.backend.application.interpretation_service_support import (
    _confirm,
    _discovery_payload,
    _record_preflight_scopes,
    _resource_challenge,
    _scan_payload,
    _service,
    _set_import_ram,
    _warn_for,
)
from tests.unit.backend.application.preprocess_test_support import (
    _write_reviewed_epoch_fixture,
)
from tests.unit.backend.path_assertions import assert_filesystem_path_lists_equal
from XBrainLab.backend.application import data_interpretation_resources as resources
from XBrainLab.backend.application import data_interpretation_review as review_module
from XBrainLab.backend.application import (
    resource_guard,
)
from XBrainLab.backend.application.commands import (
    PreviewInterpretationCommand,
    ReviewInterpretationCommand,
)
from XBrainLab.backend.application.errors import (
    PreconditionError,
)
from XBrainLab.backend.application.resource_receipt import (
    DEFAULT_RESOURCE_RECEIPT_LIMIT,
    DEFAULT_RESOURCE_RECEIPT_TTL_SECONDS,
)
from XBrainLab.backend.load_data.candidate import (
    build_interpretation_candidate,
)


@pytest.fixture
def warning_review(tmp_path, monkeypatch):
    path = tmp_path / "subject_raw.fif"
    _write_reviewed_epoch_fixture(path)
    _warn_for(monkeypatch, path)
    return ReviewInterpretationCommand(str(path))


def _discovery_challenge(service, command) -> dict[str, Any]:
    with pytest.raises(resource_guard.ResourceConfirmationRequiredError) as raised:
        run_discovery(service, command)
    return _resource_challenge(raised.value)


def test_review_warning_requires_confirmation_before_materializing_deduped_labels(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    eeg_path = source_dir / "subject.fif"
    label_path = source_dir / "subject_events.tsv"
    eeg_path.write_bytes(b"header only")
    label_path.write_text("onset\ttrial_type\n0\tleft\n", encoding="utf-8")
    service = _service()
    _warn_for(monkeypatch, eeg_path, label_path)
    scopes = _record_preflight_scopes(monkeypatch)
    build = Mock(wraps=build_interpretation_candidate)
    monkeypatch.setattr(review_module, "build_interpretation_candidate", build)
    command = ReviewInterpretationCommand(
        str(eeg_path), label_sources=[str(label_path), str(source_dir)]
    )
    challenge = _discovery_challenge(service, command)
    build.assert_not_called()
    [initial_scope] = scopes
    assert_filesystem_path_lists_equal(
        initial_scope,
        [eeg_path, label_path],
    )
    assert challenge["command_name"] == "review_interpretation"

    payload = _discovery_payload(service, _confirm(command, challenge))
    build.assert_called_once()
    assert scopes == [initial_scope, initial_scope]
    assert payload["resource_preflight"]["risk_level"] == "warning"
    assert payload["resource_preflight"]["confirmation_receipt_reused"] is True


def test_review_warning_naked_boolean_and_replay_fail_closed_with_fresh_receipt(
    warning_review, monkeypatch
):
    service = _service()
    build = Mock(wraps=build_interpretation_candidate)
    monkeypatch.setattr(review_module, "build_interpretation_candidate", build)

    first = _discovery_challenge(service, warning_review)
    naked = _discovery_challenge(
        service, replace(warning_review, resource_preflight_confirmed=True)
    )
    assert naked["challenge_id"] != first["challenge_id"]
    build.assert_not_called()

    approved = _confirm(warning_review, naked)
    payload = _discovery_payload(service, approved)
    assert payload["resource_preflight"]["confirmation_receipt_reused"] is True
    build.assert_called_once()
    replay = _discovery_challenge(service, approved)
    assert replay["challenge_id"] != naked["challenge_id"]
    build.assert_called_once()


def test_review_warning_receipt_is_discarded_when_presented_on_safe_retry(
    warning_review, monkeypatch
):
    service = _service()
    first = _discovery_challenge(service, warning_review)
    approved = _confirm(warning_review, first)
    with monkeypatch.context() as ample:
        _set_import_ram(ample, 10**12)
        payload = _discovery_payload(service, approved)
        assert payload["resource_preflight"]["risk_level"] == "safe"
    stale = _discovery_challenge(service, approved)
    assert stale["challenge_id"] != first["challenge_id"]


@pytest.mark.parametrize(
    ("changed", "fingerprint"),
    [("choices", "configuration_fingerprint"), ("recording", "scope_fingerprint")],
)
def test_review_warning_receipt_is_bound_to_source_and_choices(
    warning_review, changed, fingerprint
):
    service = _service()
    if changed == "choices":
        initial = replace(warning_review, choices={"skip_labels": False})
        changed_command = replace(initial, choices={"skip_labels": True})
    else:
        first = Path(warning_review.source_path)
        second = first.with_name("another_raw.fif")
        second.write_bytes(first.read_bytes())
        initial = warning_review
        changed_command = replace(initial, source_path=str(second))
    challenge = _discovery_challenge(service, initial)
    retry = _confirm(changed_command, challenge)
    new = _discovery_challenge(service, retry)
    assert new["challenge_id"] != challenge["challenge_id"]
    assert new[fingerprint] != challenge[fingerprint]
    assert service.snapshot().has_preview is False


def test_missing_memory_estimate_cannot_hide_a_changed_warning(tmp_path, monkeypatch):
    eeg = tmp_path / "subject_raw.fif"
    _write_reviewed_epoch_fixture(eeg)
    service = _service()
    _scan_payload(service, eeg)
    preview = PreviewInterpretationCommand()
    warnings = ()

    def without_estimate(paths):
        check = resource_guard.check_import_resource_preflight(paths)
        # File identities are known, but the provider supplied no numeric estimate.
        return replace(
            check,
            diagnostics={
                "files": check.diagnostics["files"],
                "message": " ".join(warnings),
            },
            warnings=warnings,
        )

    monkeypatch.setattr(resources, "check_import_resource_preflight", without_estimate)
    _discovery_payload(service, preview)
    warnings = ("Memory information incomplete",)
    first = _discovery_challenge(service, preview)
    warnings = ("Another application is using memory",)
    new = _discovery_challenge(service, _confirm(preview, first))
    assert new["challenge_id"] != first["challenge_id"]
    assert new["preflight_fingerprint"] != first["preflight_fingerprint"]


def test_review_warning_receipt_choice_fingerprint_is_order_independent(warning_review):
    service = _service()
    name = Path(warning_review.source_path).name
    first = {
        "skip_labels": False,
        "metadata_overrides": {name: {"session": "02", "subject": "01"}},
    }
    reordered = {
        "metadata_overrides": {name: {"subject": "01", "session": "02"}},
        "skip_labels": False,
    }
    pending = _discovery_challenge(service, replace(warning_review, choices=first))
    assert pending["configuration_fingerprint"]
    assert (
        _discovery_challenge(service, replace(warning_review, choices=reordered))
        == pending
    )


def _scanned_recording(tmp_path, monkeypatch):
    eeg = tmp_path / "first_raw.fif"
    _write_reviewed_epoch_fixture(eeg)
    service = _service()
    scan_id = _scan_payload(service, eeg)["scan_result"]["scan_id"]
    _warn_for(monkeypatch, eeg)
    return service, eeg, scan_id


def _new_preview_challenge(service, first, preview):
    new = _discovery_challenge(service, _confirm(preview, first))
    assert new["challenge_id"] != first["challenge_id"]
    assert new["command_name"] == "preview_interpretation"
    assert service.snapshot().has_preview is False
    return new


def test_review_warning_receipt_cannot_authorize_preview_command(tmp_path, monkeypatch):
    service, eeg, _ = _scanned_recording(tmp_path, monkeypatch)
    first = _discovery_challenge(service, ReviewInterpretationCommand(str(eeg)))
    assert first["command_name"] == "review_interpretation"
    _new_preview_challenge(service, first, PreviewInterpretationCommand())


def test_preview_warning_receipt_is_bound_to_exact_scan_candidate(
    tmp_path, monkeypatch
):
    service, eeg, scan_id = _scanned_recording(tmp_path, monkeypatch)
    first = _discovery_challenge(service, PreviewInterpretationCommand(scan_id=scan_id))
    second = tmp_path / "second_raw.fif"
    second.write_bytes(eeg.read_bytes())
    other_id = _scan_payload(service, second)["scan_result"]["scan_id"]
    new = _new_preview_challenge(
        service, first, PreviewInterpretationCommand(scan_id=other_id)
    )
    assert first["candidate_id"] == scan_id
    assert new["candidate_id"] == other_id


def test_preview_warning_receipt_expires_before_candidate_materialization(
    tmp_path, monkeypatch
):
    now = 100.0
    monkeypatch.setattr(time, "monotonic", lambda: now)
    service, _, _ = _scanned_recording(tmp_path, monkeypatch)
    preview = PreviewInterpretationCommand()
    first = _discovery_challenge(service, preview)
    now += DEFAULT_RESOURCE_RECEIPT_TTL_SECONDS + 1
    _new_preview_challenge(service, first, preview)


def test_preview_warning_receipt_cannot_bypass_new_blocking_preflight(
    tmp_path, monkeypatch
):
    service, _, _ = _scanned_recording(tmp_path, monkeypatch)
    preview = PreviewInterpretationCommand()
    first = _discovery_challenge(service, preview)
    _set_import_ram(monkeypatch, 1)
    with pytest.raises(PreconditionError) as raised:
        run_discovery(service, _confirm(preview, first))
    assert raised.value.diagnostics["resource_preflight"]["risk_level"] == "blocking"
    assert service.snapshot().has_preview is False


def test_review_warning_receipts_evict_oldest_after_authority_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service()
    first = tmp_path / "subject_raw.fif"
    _write_reviewed_epoch_fixture(first)
    _warn_for(monkeypatch, first)
    original = ReviewInterpretationCommand(str(first))
    oldest = _discovery_challenge(service, original)
    for index in range(DEFAULT_RESOURCE_RECEIPT_LIMIT):
        path = tmp_path / f"subject-{index}_raw.fif"
        path.write_bytes(first.read_bytes())
        _discovery_challenge(service, ReviewInterpretationCommand(str(path)))
    new = _discovery_challenge(service, _confirm(original, oldest))
    assert new["challenge_id"] != oldest["challenge_id"]
    assert service.snapshot().has_preview is False


def test_review_warning_receipt_is_consumed_before_candidate_build_failure(
    warning_review, monkeypatch
):
    service = _service()
    challenge = _discovery_challenge(service, warning_review)
    approved = _confirm(warning_review, challenge)
    build = Mock(side_effect=RuntimeError("candidate build failed"))
    monkeypatch.setattr(review_module, "build_interpretation_candidate", build)
    with pytest.raises(RuntimeError, match="candidate build failed"):
        run_discovery(service, approved)

    replay_challenge = _discovery_challenge(service, approved)
    assert replay_challenge["challenge_id"] != challenge["challenge_id"]
    build.assert_called_once()


def test_review_preflight_combines_auto_and_user_added_label_carriers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eeg_dir = tmp_path / "eeg"
    label_dir = tmp_path / "labels"
    eeg_dir.mkdir()
    label_dir.mkdir()
    eeg_path = eeg_dir / "subject.fif"
    auto_label = eeg_dir / "subject_events.tsv"
    user_label = label_dir / "subject.csv"
    eeg_path.write_bytes(b"header only")
    auto_label.write_text("onset\ttrial_type\n0\tleft\n", encoding="utf-8")
    user_label.write_text("label\nleft\n", encoding="utf-8")
    service = _service()
    scopes = _record_preflight_scopes(monkeypatch)

    run_discovery(
        service,
        ReviewInterpretationCommand(
            source_path=str(eeg_path),
            label_sources=[str(label_dir), str(user_label)],
        ),
    )

    [paths] = scopes
    assert len(paths) == 3
    assert set(paths) == {
        str(eeg_path.resolve()),
        str(auto_label.resolve()),
        str(user_label.resolve()),
    }
