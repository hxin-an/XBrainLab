"""Application boundary: application test support behavior."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock

import numpy as np
import torch

from tests.interpretation_choices import class_value_decisions
from tests.unit.backend.application.preprocess_test_support import (
    _minimal_raw,
)
from tests.unit.backend.training.option_inputs import cpu_option_args
from tests.unit.backend.training.plan_fixtures import prediction_record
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
from XBrainLab.backend.load_data import internal_events
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.model_holder import ModelHolder
from XBrainLab.backend.training.option import TrainingOption
from XBrainLab.backend.training.record import TrainRecord
from XBrainLab.backend.training.record.train import _off_class_weighting
from XBrainLab.backend.training.state import (
    TrainingOutcomeState,
    TrainingRunIdentity,
    TrainingTerminalOutcome,
)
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
    return TrainingOption(**cpu_option_args("./test-output", bs=batch_size))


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


def _saliency_recompute_service() -> tuple[
    ApplicationService,
    Trainer,
    TrainingPlanHolder,
    TrainRecord,
    object,
]:
    service = ApplicationService(Study())
    option = _valid_training_option(batch_size=1)
    model_holder = ModelHolder(
        lambda **_: torch.nn.Linear(1, 1, bias=False),
        {},
        model_id="EEGNet",
        display_name="EEGNet",
    )
    epoch_data = _positive_epoch_data()
    labels = np.asarray(epoch_data.get_label_list())
    old_eval_record = prediction_record(labels, np.eye(2)[labels], split="test")
    sample_count = len(labels)
    dataset = SimpleNamespace(
        get_name=lambda: "saliency-dataset",
        get_epoch_data=lambda: epoch_data,
        get_test_len=lambda: sample_count,
        get_val_len=lambda: 0,
        train_mask=np.ones(sample_count, dtype=bool),
        val_mask=np.zeros(sample_count, dtype=bool),
        test_mask=np.ones(sample_count, dtype=bool),
    )
    record = object.__new__(TrainRecord)
    record._state_tracker = None
    record.epoch = option.epoch
    record.option = option
    record.eval_record = old_eval_record
    record.model = model_holder.get_model(epoch_data.get_model_args())
    record.repeat = 0
    record.seed = option.get_seed_for_repeat(record.repeat)
    record.plan_id = "saliency-plan"
    record.model_identity = model_holder.catalog_identity
    record.class_weighting = _off_class_weighting()

    holder = object.__new__(TrainingPlanHolder)
    holder.model_holder = model_holder
    holder.dataset = cast(Any, dataset)
    holder.option = option
    holder.plan_id = "saliency-plan"
    holder.saliency_params = {"Gradient": {}}
    holder.train_record_list = [record]
    holder._state_tracker = None
    holder._interrupt = Event()
    holder.error = None
    holder.status = "Done"
    trainer = Trainer([holder])
    service.study.training_manager.apply_configuration(
        model_holder=model_holder, training_option=option
    )
    service.study.training_manager.trainer = trainer
    service.study.training_manager.saliency_params = holder.saliency_params
    return service, trainer, holder, record, old_eval_record


def _mark_training_completed(trainer):
    run = TrainingRunIdentity(
        trainer_id=trainer.get_state_snapshot_identity(),
        run_id=1,
    )
    trainer._terminal_outcome = TrainingTerminalOutcome(
        state=TrainingOutcomeState.COMPLETED,
        run=run,
    )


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


def assert_training_publication_restored(
    service: ApplicationService, publication_before
) -> None:
    publication_after = service.get_view_publication()
    assert (
        replace(
            publication_after.state.training,
            read_generation=publication_before.state.training.read_generation,
        )
        == publication_before.state.training
    )
    assert publication_after.training_history == publication_before.training_history


def trial_order_label_choice():
    return {
        "label_field": "classlabel",
        "target_event_codes": ["768"],
        "placement_method": "eeg_event",
        "time_model": "trial_order",
        "granularity": "trial",
    }


def _patch_internal_events(
    monkeypatch: Any,
    events_by_file: dict[str, dict[str, dict[str, Any]]],
) -> None:
    def read_events(path: str) -> dict[str, Any]:
        name = Path(str(path)).name
        return {"events": events_by_file.get(name, events_by_file.get("*", {}))}

    monkeypatch.setattr(
        internal_events,
        "_read_internal_events_for_file",
        read_events,
    )


def mixed_placement_sources(tmp_path: Path, monkeypatch):
    """A trial-order MAT and a timed TSV cannot share one placement mode."""
    from scipy.io import savemat

    folder = tmp_path / "mixed_label_placement"
    folder.mkdir()
    first, second = folder / "A01T.gdf", folder / "B01T.gdf"
    first.write_bytes(b"reviewed sequence EEG")
    second.write_bytes(b"reviewed timestamp EEG")
    sequence, timed = folder / "A01T.mat", folder / "B01T_events.tsv"
    savemat(sequence, {"classlabel": [[1, 2]]})
    timed.write_text("onset\ttrial_type\n0.5\tleft\n1.5\tright\n", encoding="utf-8")
    _patch_internal_events(
        monkeypatch, {first.name: {"768": {"count": 2, "description": "768"}}}
    )
    carriers = {
        str(sequence): {
            **trial_order_label_choice(),
            "value_decisions": class_value_decisions(
                {"1": "Left hand", "2": "Right hand"}
            ),
        },
        str(timed): {
            "label_field": "trial_type",
            "anchor": "onset",
            "placement_method": "time_field",
            "time_model": "seconds",
            "granularity": "trial",
            "value_decisions": class_value_decisions(
                {"left": "Left hand", "right": "Right hand"}
            ),
        },
    }
    return first, second, {"label_carrier_choices": carriers}


def _configured_training_service() -> ApplicationService:
    service = ApplicationService(Study())
    _prepare_saved_training_split(service)
    service.study.training_manager.apply_configuration(
        model_holder=_valid_model_holder(), training_option=_valid_training_option()
    )
    return service
