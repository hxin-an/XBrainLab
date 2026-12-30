"""Shared recording, review and synchronization fixtures for import commands."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from threading import Event

import pytest

from tests.interpretation_choices import class_value_decisions
from tests.unit.backend.application.application_test_support import (
    THREAD_WATCHDOG_SECONDS,
    _paused_command,
)
from tests.unit.backend.application.preprocess_test_support import (
    _minimal_raw,
)
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    PreviewInterpretationCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
    data_interpretation_review,
)
from XBrainLab.backend.study import Study


@contextmanager
def _paused_import(service, command, started, release):
    operation = service.begin_owned_operation(command)
    with _paused_command(
        service,
        command,
        operation,
        started=started,
        release=release,
        name=command.name.value,
    ) as results:
        yield operation, results
    assert len(results) == 1


def _pause_import_step(
    monkeypatch: pytest.MonkeyPatch,
    target_name: str,
    *,
    owner=data_interpretation_review,
):
    started = Event()
    release = Event()
    original = getattr(owner, target_name)

    def paused(*args, **kwargs):
        if not release.is_set():
            started.set()
            assert release.wait(timeout=THREAD_WATCHDOG_SECONDS)
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, target_name, paused)
    return started, release


def _service_with_previous_recording(tmp_path: Path):
    old_path = tmp_path / "previous.fif"
    old_raw = _minimal_raw(old_path)
    study = Study()
    study.set_loaded_data_list([old_raw], force_update=True)
    service = ApplicationService(study)
    return service, old_raw


def _apply_preview(service, source_dir, preview):
    assert service.execute(ScanSourceCommand(source_path=str(source_dir))).ok
    assert service.execute(preview).ok
    assert service.execute(ValidateInterpretationCommand()).ok
    return service.execute(ApplyInterpretationCommand(confirmed=True))


def _sample_preview(path: Path, *, event_roles=None, **fields):
    choices = {
        "label_carrier_choices": {
            str(path): {
                "label_field": "classlabel",
                "anchor": "cue_onset",
                "time_model": "sample_index",
                "sample_index_base": "zero_based",
                "sample_index_origin": "recording_relative",
                "granularity": "trial",
                "value_decisions": class_value_decisions(
                    {"1": "left hand", "2": "right hand"}
                ),
                **fields,
            }
        }
    }
    if event_roles is not None:
        choices["event_roles"] = event_roles
    return PreviewInterpretationCommand(choices=choices)


def _source(
    tmp_path: Path, folder: str, eeg_name: str = "A01T.gdf"
) -> tuple[Path, Path]:
    source = tmp_path / folder
    source.mkdir()
    eeg = source / eeg_name
    eeg.write_bytes(b"not loaded during scan")
    return source, eeg
