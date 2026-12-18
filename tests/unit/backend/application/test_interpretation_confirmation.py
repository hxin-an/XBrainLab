"""Resource warnings and command-scoped confirmation."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from tests.unit.backend.application.discovery_commands import (
    resource_preflight,
    run_discovery,
    track_preflight,
)
from tests.unit.backend.application.interpretation_service_support import (
    _discovery_payload,
    _record_preflight_scopes,
    _resource_challenge,
    _scan_payload,
    _service,
)
from tests.unit.backend.path_assertions import assert_filesystem_path_lists_equal
from XBrainLab.backend.application import (
    data_interpretation_resources as resources,
)
from XBrainLab.backend.application import data_interpretation_review as review_module
from XBrainLab.backend.application import (
    resource_guard,
)
from XBrainLab.backend.application.commands import (
    PreviewInterpretationCommand,
    ReviewInterpretationCommand,
    ScanSourceCommand,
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


def _review(
    source: Path, challenge: dict | None = None, **options
) -> ReviewInterpretationCommand:
    if challenge is not None:
        options.update(
            resource_preflight_confirmed=True,
            resource_preflight_token=challenge["challenge_id"],
        )
    return ReviewInterpretationCommand(source_path=str(source), **options)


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
    scopes = _record_preflight_scopes(monkeypatch, "warning")
    build = Mock(wraps=build_interpretation_candidate)
    monkeypatch.setattr(review_module, "build_interpretation_candidate", build)
    challenge = _discovery_challenge(
        service,
        _review(eeg_path, label_sources=[str(label_path), str(source_dir)]),
    )

    build.assert_not_called()
    [initial_scope] = scopes
    assert_filesystem_path_lists_equal(
        initial_scope,
        [eeg_path, label_path],
    )
    assert challenge["command_name"] == "review_interpretation"

    payload = _discovery_payload(
        service,
        _review(eeg_path, challenge, label_sources=[str(label_path), str(source_dir)]),
    )

    build.assert_called_once()
    assert scopes == [initial_scope, initial_scope]
    assert payload["resource_preflight"]["risk_level"] == "warning"
    assert payload["resource_preflight"]["confirmation_receipt_reused"] is True


@pytest.fixture(name="eeg_path")
def _eeg_path(tmp_path):
    path = tmp_path / "subject.fif"
    path.write_bytes(b"header only")
    return path


def test_review_warning_naked_boolean_and_replay_fail_closed_with_fresh_receipt(
    eeg_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service()
    track_preflight(monkeypatch, risk="warning")
    build = Mock(wraps=build_interpretation_candidate)
    monkeypatch.setattr(review_module, "build_interpretation_candidate", build)

    first_challenge = _discovery_challenge(service, _review(eeg_path))

    naked_challenge = _discovery_challenge(
        service,
        _review(eeg_path, resource_preflight_confirmed=True),
    )
    assert naked_challenge["challenge_id"] != first_challenge["challenge_id"]
    build.assert_not_called()

    payload = _discovery_payload(service, _review(eeg_path, naked_challenge))
    assert payload["resource_preflight"]["confirmation_receipt_reused"] is True
    build.assert_called_once()

    replay_challenge = _discovery_challenge(service, _review(eeg_path, naked_challenge))
    assert replay_challenge["challenge_id"] != naked_challenge["challenge_id"]
    build.assert_called_once()


def test_review_warning_receipt_is_discarded_when_presented_on_safe_retry(
    eeg_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service()
    risk_levels = iter(("warning", "safe", "warning"))

    monkeypatch.setattr(
        resources,
        "check_import_resource_preflight",
        lambda paths: resource_preflight(next(risk_levels), paths),
    )

    first_challenge = _discovery_challenge(service, _review(eeg_path))

    _discovery_payload(service, _review(eeg_path, first_challenge))

    stale_challenge = _discovery_challenge(service, _review(eeg_path, first_challenge))

    assert stale_challenge["challenge_id"] != first_challenge["challenge_id"]


@pytest.mark.parametrize(
    ("changed", "fingerprint"),
    [("choices", "configuration_fingerprint"), ("recording", "scope_fingerprint")],
)
def test_review_warning_receipt_is_bound_to_source_and_choices(
    tmp_path, monkeypatch, changed, fingerprint
):
    first = tmp_path / "first.fif"
    second = tmp_path / "second.fif"
    first.write_bytes(b"first header")
    second.write_bytes(b"second header")
    service = _service()
    track_preflight(monkeypatch, risk="warning")
    initial = (
        _review(first, choices={"skip_labels": False})
        if changed == "choices"
        else _review(first)
    )
    challenge = _discovery_challenge(service, initial)
    retry = (
        _review(first, challenge, choices={"skip_labels": True})
        if changed == "choices"
        else _review(second, challenge)
    )
    new = _discovery_challenge(service, retry)
    assert new["challenge_id"] != challenge["challenge_id"]
    assert new[fingerprint] != challenge[fingerprint]
    assert service.snapshot().has_preview is False


def test_review_warning_receipt_choice_fingerprint_is_order_independent(
    eeg_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service()
    track_preflight(monkeypatch, risk="warning")
    first_choices = {
        "skip_labels": False,
        "metadata_overrides": {
            eeg_path.name: {"session": "02", "subject": "01"},
        },
    }
    reordered_choices = {
        "metadata_overrides": {
            eeg_path.name: {"subject": "01", "session": "02"},
        },
        "skip_labels": False,
    }

    first_challenge = _discovery_challenge(
        service,
        _review(eeg_path, choices=first_choices),
    )

    reordered_challenge = _discovery_challenge(
        service,
        _review(eeg_path, choices=reordered_choices),
    )

    assert reordered_challenge["challenge_id"] == first_challenge["challenge_id"]
    assert (
        reordered_challenge["configuration_fingerprint"]
        == first_challenge["configuration_fingerprint"]
    )


def test_review_warning_receipt_cannot_authorize_preview_command(
    eeg_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service()
    run_discovery(service, ScanSourceCommand(source_path=str(eeg_path)))
    track_preflight(monkeypatch, risk="warning")

    review_challenge = _discovery_challenge(service, _review(eeg_path))

    preview_challenge = _discovery_challenge(
        service,
        PreviewInterpretationCommand(
            resource_preflight_confirmed=True,
            resource_preflight_token=review_challenge["challenge_id"],
        ),
    )

    assert review_challenge["command_name"] == "review_interpretation"
    assert preview_challenge["command_name"] == "preview_interpretation"
    assert preview_challenge["challenge_id"] != review_challenge["challenge_id"]
    assert service.snapshot().has_preview is False


def test_preview_warning_receipt_is_bound_to_exact_scan_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_eeg = tmp_path / "first.fif"
    second_eeg = tmp_path / "second.fif"
    first_eeg.write_bytes(b"first header")
    second_eeg.write_bytes(b"second header")
    service = _service()
    first_scan_payload = _scan_payload(service, first_eeg)
    first_scan_id = first_scan_payload["scan_result"]["scan_id"]
    track_preflight(monkeypatch, risk="warning")

    first_challenge = _discovery_challenge(
        service, PreviewInterpretationCommand(scan_id=first_scan_id)
    )

    second_scan_payload = _scan_payload(service, second_eeg)
    second_scan_id = second_scan_payload["scan_result"]["scan_id"]
    changed_challenge = _discovery_challenge(
        service,
        PreviewInterpretationCommand(
            scan_id=second_scan_id,
            resource_preflight_confirmed=True,
            resource_preflight_token=first_challenge["challenge_id"],
        ),
    )

    assert first_challenge["candidate_id"] == first_scan_id
    assert changed_challenge["candidate_id"] == second_scan_id
    assert changed_challenge["challenge_id"] != first_challenge["challenge_id"]
    assert service.snapshot().has_preview is False


def test_review_warning_receipts_evict_oldest_after_authority_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service()
    track_preflight(monkeypatch, risk="warning")
    challenges: list[tuple[Path, dict[str, Any]]] = []
    for index in range(DEFAULT_RESOURCE_RECEIPT_LIMIT + 1):
        eeg_path = tmp_path / f"subject-{index}.fif"
        eeg_path.write_bytes(f"header-{index}".encode())
        challenge = _discovery_challenge(service, _review(eeg_path))
        challenges.append((eeg_path, challenge))

    oldest_path, oldest_challenge = challenges[0]
    evicted_challenge = _discovery_challenge(
        service, _review(oldest_path, oldest_challenge)
    )

    assert evicted_challenge["challenge_id"] != oldest_challenge["challenge_id"]
    assert service.snapshot().has_preview is False


def test_preview_warning_receipt_expires_before_candidate_materialization(
    eeg_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monotonic_now = 100.0
    monkeypatch.setattr(time, "monotonic", lambda: monotonic_now)
    service = _service()
    run_discovery(service, ScanSourceCommand(source_path=str(eeg_path)))
    track_preflight(monkeypatch, risk="warning")

    first_challenge = _discovery_challenge(service, PreviewInterpretationCommand())

    monotonic_now += DEFAULT_RESOURCE_RECEIPT_TTL_SECONDS + 1.0
    expired_challenge = _discovery_challenge(
        service,
        PreviewInterpretationCommand(
            resource_preflight_confirmed=True,
            resource_preflight_token=first_challenge["challenge_id"],
        ),
    )

    assert expired_challenge["challenge_id"] != first_challenge["challenge_id"]
    assert service.snapshot().has_preview is False


def test_review_warning_receipt_is_consumed_before_candidate_build_failure(
    eeg_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service()
    track_preflight(monkeypatch, risk="warning")

    challenge = _discovery_challenge(service, _review(eeg_path))

    build = Mock(side_effect=RuntimeError("candidate build failed"))
    monkeypatch.setattr(review_module, "build_interpretation_candidate", build)
    with pytest.raises(RuntimeError, match="candidate build failed"):
        run_discovery(service, _review(eeg_path, challenge))

    replay_challenge = _discovery_challenge(service, _review(eeg_path, challenge))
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


def test_preview_warning_receipt_cannot_bypass_new_blocking_preflight(
    eeg_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service()
    run_discovery(service, ScanSourceCommand(source_path=str(eeg_path)))
    preflights = iter(
        (
            resource_preflight("warning", [str(eeg_path)]),
            resource_preflight("blocking", [str(eeg_path)]),
        )
    )
    monkeypatch.setattr(
        resources,
        "check_import_resource_preflight",
        lambda _paths: next(preflights),
    )

    challenge = _discovery_challenge(service, PreviewInterpretationCommand())

    with pytest.raises(PreconditionError, match="resource risk: blocking"):
        run_discovery(
            service,
            PreviewInterpretationCommand(
                resource_preflight_confirmed=True,
                resource_preflight_token=challenge["challenge_id"],
            ),
        )

    assert service.snapshot().has_preview is False
