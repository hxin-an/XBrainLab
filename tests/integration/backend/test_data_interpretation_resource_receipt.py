"""Low-mock one-shot resource receipt workflow through ApplicationService."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import mne
import numpy as np
import pytest

from tests.unit.backend.resource_fixtures import stub_system_ram
from XBrainLab.backend.application import (
    ApplicationService,
    ErrorType,
    ReviewInterpretationCommand,
    data_interpretation_resources,
    resource_guard,
)


def test_review_resource_warning_requires_and_consumes_exact_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eeg_path = _write_raw_fif(tmp_path / "sub-01_task-mi_raw.fif")

    estimate = resource_guard.check_import_resource_preflight([str(eeg_path)])
    required = estimate.diagnostics["required_memory_bytes"]
    stub_system_ram(monkeypatch, available=required * 10 // 7)
    application = ApplicationService()
    command = ReviewInterpretationCommand(
        source_path=str(eeg_path), choices={"skip_labels": True}
    )
    challenged = application.execute(command)

    assert challenged.failed
    assert challenged.error_type is ErrorType.CONFIRMATION_REQUIRED
    challenge = challenged.diagnostics["resource_preflight"]["confirmation_challenge"]
    assert challenge["command_name"] == "review_interpretation"
    assert challenge["configuration_fingerprint"]
    assert challenge["preflight_fingerprint"]

    approved = replace(
        command,
        resource_preflight_confirmed=True,
        resource_preflight_token=challenge["challenge_id"],
    )
    stub_system_ram(monkeypatch, available=required * 3 // 2)
    pending = application.execute(command)
    assert pending.error_type is ErrorType.CONFIRMATION_REQUIRED
    latest = pending.diagnostics["resource_preflight"]
    assert latest["confirmation_challenge"] == challenge
    assert latest["available_memory_bytes"] == required * 3 // 2
    assert (
        latest["warnings"] != challenged.diagnostics["resource_preflight"]["warnings"]
    )

    reviewed = application.execute(approved)

    assert reviewed.ok
    current = reviewed.diagnostics["resource_preflight"]
    assert current["confirmation_receipt_reused"] is True
    assert reviewed.diagnostics["candidate"]["selected_eeg_files"] == [
        str(eeg_path.resolve())
    ]

    assert current["risk_level"] == "warning"
    assert current["available_memory_bytes"] == required * 3 // 2
    assert current["warnings"] == latest["warnings"]
    replayed = application.execute(approved)
    assert replayed.failed
    assert replayed.error_type is ErrorType.CONFIRMATION_REQUIRED
    replay_challenge = replayed.diagnostics["resource_preflight"][
        "confirmation_challenge"
    ]
    assert replay_challenge["challenge_id"] != challenge["challenge_id"]


@pytest.mark.parametrize("change", ["threshold", "unknown", "other-warning"])
def test_review_rejects_changed_risk_before_import(tmp_path, monkeypatch, change):
    eeg_path = _write_raw_fif(tmp_path / "sub-01_task-mi_raw.fif")
    check = resource_guard.check_import_resource_preflight
    required = check([str(eeg_path)]).diagnostics["required_memory_bytes"]
    stub_system_ram(monkeypatch, available=required * 3 // 2)
    application = ApplicationService()
    command = ReviewInterpretationCommand(source_path=str(eeg_path))
    first = application.execute(command)
    assert first.error_type is ErrorType.CONFIRMATION_REQUIRED
    original = first.diagnostics["resource_preflight"]
    assert original["risk_level"] == "warning"

    if change == "threshold":
        monkeypatch.setattr(resource_guard, "RAM_WARNING_RATIO", 0.61)
    elif change == "unknown":
        stub_system_ram(monkeypatch, available=None)
    else:

        def revised_warning(paths):
            result = check(paths)
            message = (
                result.message + "\nAvailable RAM: other applications may be affected."
            )
            return replace(
                result,
                warnings=(message,),
                diagnostics={**result.diagnostics, "message": message},
            )

        monkeypatch.setattr(
            data_interpretation_resources,
            "check_import_resource_preflight",
            revised_warning,
        )
    retry = replace(
        command,
        resource_preflight_confirmed=True,
        resource_preflight_token=original["confirmation_token"],
    )
    changed = application.execute(retry)
    assert changed.error_type is ErrorType.CONFIRMATION_REQUIRED
    current = changed.diagnostics["resource_preflight"]
    assert current["risk_level"] == ("unknown" if change == "unknown" else "warning")
    assert current["confirmation_token"] != original["confirmation_token"]


def _write_raw_fif(path: Path) -> Path:
    info = mne.create_info(["C3", "C4"], sfreq=128.0, ch_types="eeg")
    raw = mne.io.RawArray(np.zeros((2, 256), dtype=np.float64), info)
    raw.save(path, overwrite=True, verbose="ERROR")
    return path
