"""Epoch dialog reads must stay detached behind ApplicationService."""

from __future__ import annotations

from contextlib import closing
from threading import Event, Thread
from time import monotonic

import mne
import numpy as np
import pytest

from XBrainLab.backend.application.commands import CommandName
from XBrainLab.backend.application.service import ApplicationService
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.study import Study


def _preprocessed_recording(subject: str, sfreq: float) -> Raw:
    signal = mne.io.RawArray(
        np.zeros((1, 1000)), mne.create_info(["Cz"], sfreq, "eeg"), verbose=False
    )
    recording = Raw(f"/tmp/sub-{subject}_task-mi_raw.fif", signal)
    recording.set_event(
        np.array([[0, 0, 1], [250, 0, 2], [500, 0, 1]]),
        {"Left hand": 1, "Right hand": 2},
    )
    recording.set_labels_imported(True)
    return recording


def test_application_service_with_missing_runtime_hint_is_unavailable() -> None:
    study = Study()
    study.set_loaded_data_list([_preprocessed_recording("01", 250)])
    with closing(ApplicationService(study)) as service:
        first = service.get_epoch_dialog_context()
        assert first.publication_generation == service.get_view_publication().generation

    assert first.usable is False
    assert first.epoch_setup is None
    assert first.epoch_handoff is None
    assert "needs review" in str(first.unavailable_reason)


def test_mixed_sampling_epoch_context_disables_create_epoch_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    study = Study()
    study.set_loaded_data_list(
        [_preprocessed_recording("01", 100), _preprocessed_recording("02", 256)]
    )

    def unexpected_read(*args, **kwargs):
        pytest.fail("readiness must not materialize signal data")

    monkeypatch.setattr(mne.io.RawArray, "get_data", unexpected_read)
    with closing(ApplicationService(study)) as service:
        capability = service.get_capabilities().get(CommandName.CREATE_EPOCH)
        dialog_context = service.get_epoch_dialog_context()

    assert capability.enabled is False
    assert capability.reasons == [
        "Selected EEG files use different sampling frequencies (100 Hz, 256 Hz). "
        "Resample them to one shared rate before creating epochs."
    ]
    assert dialog_context.usable is False
    assert dialog_context.capability == capability


def test_epoch_context_absorbs_brief_background_publication_commit(
    request: pytest.FixtureRequest,
) -> None:
    service = ApplicationService()
    request.addfinalizer(service.close)
    lock_held = Event()
    brief_delay = Event()

    def _brief_publication_commit() -> None:
        with service._command_lock:
            lock_held.set()
            brief_delay.wait(timeout=0.02)

    worker = Thread(target=_brief_publication_commit)
    worker.start()
    assert lock_held.wait(timeout=1.0)

    started = monotonic()
    context = service.get_epoch_dialog_context()
    elapsed = monotonic() - started
    worker.join(timeout=1.0)

    assert worker.is_alive() is False
    assert context.unavailable_reason != (
        "EEG epoch setup is busy. Wait for the current action and retry."
    )
    assert elapsed < 0.2
