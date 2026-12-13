"""Application boundary: application test support behavior."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread
from typing import Any
from unittest.mock import MagicMock

import numpy as np
import torch

from tests.unit.backend.application.preprocess_test_support import (
    _minimal_raw,
)
from XBrainLab.backend.application import (
    ApplicationService,
    CommandResult,
    PreviewInterpretationCommand,
    SaveDatasetSplitCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.backend.dataset.epochs import Epochs, EpochWindowProvenance
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.model_holder import ModelHolder
from XBrainLab.backend.training.option import TrainingEvaluation, TrainingOption
from XBrainLab.backend.training.trainer import Trainer
from XBrainLab.backend.training.training_plan import TrainingPlanHolder

THREAD_WATCHDOG_SECONDS = 5.0


@contextmanager
def _paused_command(
    service: ApplicationService,
    command,
    operation,
    *,
    started: Event,
    release: Event,
    name: str | None = None,
):
    """Always release a paused service command, even if a concurrent assertion fails."""
    results: list[CommandResult] = []
    worker = Thread(
        target=lambda: results.append(
            service.execute(command, operation_id=operation.operation_id)
        ),
        name=name,
    )
    worker.start()
    try:
        assert started.wait(timeout=THREAD_WATCHDOG_SECONDS)
        yield results
    finally:
        release.set()
        worker.join(timeout=THREAD_WATCHDOG_SECONDS)
        assert not worker.is_alive()


def _review_rest_recording(service: ApplicationService, eeg: Path, subject="subject01"):
    assert service.execute(ScanSourceCommand(source_path=str(eeg.parent))).ok
    metadata = {"subject": subject, "session": "session-01", "task": "rest", "run": "1"}
    assert service.execute(
        PreviewInterpretationCommand(
            choices={"metadata_overrides": {eeg.name: metadata}}
        )
    ).ok
    result = service.execute(ValidateInterpretationCommand())
    assert result.ok
    return result


def _use_test_raw_factory(
    service: ApplicationService,
    loaded: Raw | dict[str, Raw] | None = None,
) -> MagicMock:
    """Install the real detached-import seam without mocking Study mutation."""

    def load(path: str) -> Raw:
        if isinstance(loaded, dict):
            selected = loaded.get(str(path)) or loaded.get(Path(path).name)
            if selected is not None:
                return selected
        elif loaded is not None:
            return loaded
        return _minimal_raw(Path(path))

    load_mock = MagicMock(side_effect=load)
    service.dataset._read_recording = load_mock
    return load_mock


def _recording_service(loaded: Raw | dict[str, Raw] | None = None):
    """Use a real fresh study and observe only the detached recording read."""
    service = ApplicationService(Study())
    return service, _use_test_raw_factory(service, loaded)


def _validated_candidate(service: ApplicationService, **choices: Any) -> str:
    preview = service.execute(PreviewInterpretationCommand(choices=choices))
    assert preview.ok
    candidate_id = preview.diagnostics["candidate"]["candidate_id"]
    assert service.execute(ValidateInterpretationCommand(candidate_id=candidate_id)).ok
    return candidate_id


def _review_replacement(
    service: ApplicationService, eeg_path: Path, *others: Path
) -> str:
    assert service.execute(ScanSourceCommand(source_path=str(eeg_path.parent))).ok
    return _validated_candidate(
        service,
        selected_eeg_files=[str(path) for path in (eeg_path, *others)],
        skip_labels=True,
    )


def _valid_model_holder() -> ModelHolder:
    return ModelHolder(torch.nn.Identity, {})


def _valid_training_option(*, batch_size: int = 4) -> TrainingOption:
    return TrainingOption(
        output_dir="./test-output",
        optim=torch.optim.Adam,
        optim_params={},
        use_cpu=True,
        gpu_idx=None,
        epoch=1,
        bs=batch_size,
        lr=0.001,
        checkpoint_epoch=0,
        evaluation_option=TrainingEvaluation.LAST_EPOCH,
        repeat_num=1,
    )


def _publish_mock_training_identity(service: ApplicationService) -> None:
    """Keep mocked starts honest about the typed runtime identity contract."""
    trainer = Trainer([])
    trainer.run(interact=False)
    service.study.training_manager.trainer = trainer


def _positive_epoch_data() -> Epochs:
    labels = np.array([0, 1, 0, 1, 0, 1], dtype=int)
    event_names = ("Left hand", "Right hand")
    epoch_data = Epochs([])
    epoch_data.data = np.zeros((len(labels), 2, 16), dtype=np.float32)
    epoch_data.event_id = {
        name: identifier for identifier, name in enumerate(event_names)
    }
    epoch_data.label_map = {
        identifier: name for name, identifier in epoch_data.event_id.items()
    }
    epoch_data.label = labels
    epoch_data.subject = np.zeros(len(labels), dtype=int)
    epoch_data.session = np.zeros(len(labels), dtype=int)
    epoch_data.idx = np.arange(len(labels), dtype=int)
    epoch_data.trial_group = np.arange(len(labels), dtype=int)
    epoch_data.subject_map = {0: "S01"}
    epoch_data.session_map = {0: "001"}
    epoch_data.ch_names = ["C3", "C4"]
    epoch_data.sfreq = 128.0
    epoch_data.epoch_window_provenance = tuple(
        EpochWindowProvenance(
            source_recording_id=f"content-sha256:{'a' * 64}",
            event_sample=index * 32,
            window_start_sample=index * 32,
            window_end_sample_exclusive=index * 32 + 16,
            source_sfreq=128.0,
            epoch_sfreq=128.0,
            tmin_seconds=0.0,
            tmax_seconds=15 / 128,
            source_coordinates_verified=True,
        )
        for index in range(len(labels))
    )
    return epoch_data


def _prepare_saved_training_split(service: ApplicationService) -> dict[str, Any]:
    """Prepare one real, audited split through the deferred public contract."""
    service.study.data_manager.loaded_data_list = [
        _minimal_raw(Path("/tmp/application-service-training.fif"))
    ]
    service.study.data_manager.epoch_data = _positive_epoch_data()

    saved = service.execute(SaveDatasetSplitCommand(split_strategy="trial"))
    assert saved.ok is True
    assert saved.state.dataset.split_spec_saved is True
    assert saved.state.dataset.split_materialized is False

    candidate = service.dataset_generation.prepare_saved_split_candidate()
    prepared = service.dataset_generation.commit_prepared_split(candidate)
    state = service.get_state()
    assert prepared["materialized"] is True
    assert prepared["split_audit"]["ok"] is True
    assert state.dataset.split_spec_saved is True
    assert state.dataset.split_materialized is True
    return prepared


class _SlowCancellationPlan(TrainingPlanHolder):
    """Keep the worker alive after interruption until the test releases cleanup."""

    def __init__(self) -> None:
        self.started = Event()
        self.release = Event()
        self.interrupt_requested = Event()
        self.error: str | None = None
        self.tracker = None

    def bind_state_tracker(self, tracker) -> None:
        self.tracker = tracker

    def get_name(self) -> str:
        return "Slow cancellation plan"

    def get_plans(self) -> list[Any]:
        return []

    def get_training_status(self) -> str:
        return "Pending"

    def train(self) -> None:
        self.started.set()
        assert self.release.wait(timeout=THREAD_WATCHDOG_SECONDS)

    def set_interrupt(self) -> None:
        self.interrupt_requested.set()

    def clear_interrupt(self) -> None:
        self.interrupt_requested.clear()


class _RecoveryBlockingPlan(_SlowCancellationPlan):
    """Only a stop request releases this plan."""

    def __init__(self):
        super().__init__()
        self.release = self.interrupt_requested

    def get_name(self):
        return "Blocking plan"


def _raw_mock():
    raw = MagicMock(spec=Raw)
    raw.get_filename.return_value = "sample.fif"
    raw.get_filepath.return_value = "/tmp/sample.fif"
    raw.get_subject_name.return_value = "S01"
    raw.get_session_name.return_value = "001"
    raw.get_nchan.return_value = 2
    raw.get_sfreq.return_value = 100.0
    raw.get_epoch_duration.return_value = 100
    raw.is_raw.return_value = True
    mne_raw = MagicMock()
    mne_raw.ch_names = ["C3", "C4"]
    mne_raw.annotations = []
    raw.get_mne.return_value = mne_raw
    return raw
