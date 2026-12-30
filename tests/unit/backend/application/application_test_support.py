"""Application boundary: application test support behavior."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from typing import Any, TypeVar

import numpy as np
import torch

from tests.interpretation_choices import class_value_decisions
from tests.split_data import split_epochs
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
from XBrainLab.backend.dataset.dataset import Dataset
from XBrainLab.backend.dataset.epochs import Epochs
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.load_data import internal_events
from XBrainLab.backend.splitting.config import DataSplittingConfig
from XBrainLab.backend.splitting.options import TrainingType
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.model_holder import ModelHolder
from XBrainLab.backend.training.option import TrainingOption
from XBrainLab.backend.training.record import TrainRecord
from XBrainLab.backend.training.state import (
    PostTrainingSaliencyPhase,
    PostTrainingSaliencyStatus,
    TrainingOutcomeState,
    TrainingRunIdentity,
    TrainingTerminalOutcome,
)
from XBrainLab.backend.training.trainer import Trainer
from XBrainLab.backend.training.training_plan import TrainingPlanHolder

THREAD_WATCHDOG_SECONDS = 5.0
_T = TypeVar("_T")


def while_command_locked(
    service: ApplicationService, call: Callable[[], _T], *, timeout: float = 0.2
) -> _T:
    """Run on another thread. Release the lock before joining even on timeout."""
    with ThreadPoolExecutor(max_workers=1) as pool, service._command_lock:
        pool.submit(monotonic).result(timeout=THREAD_WATCHDOG_SECONDS)
        started = monotonic()
        result = pool.submit(call).result(timeout=timeout)
        assert monotonic() - started < timeout
        return result


def _cancelled_saliency() -> PostTrainingSaliencyStatus:
    return PostTrainingSaliencyStatus(
        phase=PostTrainingSaliencyPhase.CANCELLED,
        generation=1,
        run=TrainingRunIdentity(trainer_id="trainer-1", run_id=1),
        training_generation=None,
        methods=("Gradient",),
        message="Automatic saliency was cancelled.",
    )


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
) -> list[str]:
    reads: list[str] = []

    def load(path: str) -> Raw:
        reads.append(path)
        if isinstance(loaded, dict):
            selected = loaded.get(str(path)) or loaded.get(Path(path).name)
            if selected is not None:
                return selected
        elif loaded is not None:
            return loaded
        return _minimal_raw(Path(path))

    service.dataset._read_recording = load
    return reads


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
    return split_epochs(
        stride=32,
        samples=16,
        class_names=("Left hand", "Right hand"),
        pairs=3,
        recording_id=f"content-sha256:{'a' * 64}",
    )


def _saliency_recompute_service(
    tmp_path: Path,
) -> tuple[
    ApplicationService,
    Trainer,
    TrainingPlanHolder,
    TrainRecord,
    object,
]:
    service = ApplicationService(Study())
    option = TrainingOption(**cpu_option_args(str(tmp_path), bs=1))
    model_holder = ModelHolder(
        lambda **_: torch.nn.Sequential(
            torch.nn.Flatten(), torch.nn.Linear(32, 2, bias=False)
        ),
        {},
        model_id="EEGNet",
        display_name="EEGNet",
    )
    epochs = split_epochs(
        stride=32, samples=16, class_names=("Left hand", "Right hand")
    )
    dataset = Dataset(epochs, DataSplittingConfig(TrainingType.FULL, False, [], []))
    dataset.set_name("saliency-dataset")
    dataset.set_test(np.arange(12) >= 6)
    dataset.set_remaining_to_train()
    holder = TrainingPlanHolder(model_holder, dataset, option, {"Gradient": {}})
    record = holder.train_record_list[0]
    record.epoch = option.epoch
    labels = np.asarray(epochs.get_label_list())[dataset.test_mask]
    old_eval_record = prediction_record(labels, np.eye(2)[labels], split="test")
    record.eval_record = old_eval_record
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


def _sample_recording(filename: str = "sample.fif") -> Raw:
    raw = _minimal_raw(Path("/tmp") / filename, channel_names=("C3", "C4"))
    raw.set_subject_name("S01")
    raw.set_session_name("001")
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


def _use_trainer_for_plan_generation(
    service: ApplicationService, trainer: Trainer
) -> None:
    def generate_plan(*, force_update: bool = False, append: bool = False) -> None:
        service.study.training_manager.trainer = trainer

    service.study.generate_plan = generate_plan  # type: ignore[method-assign]


def _configured_training_service() -> ApplicationService:
    service = ApplicationService(Study())
    _prepare_saved_training_split(service)
    service.study.training_manager.apply_configuration(
        model_holder=_valid_model_holder(), training_option=_valid_training_option()
    )
    return service
