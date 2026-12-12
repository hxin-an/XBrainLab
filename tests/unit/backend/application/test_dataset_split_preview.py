"""Detached dataset-splitting context and preview publication contracts."""

from __future__ import annotations

import inspect
import threading
from collections.abc import Callable
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import mne
import numpy as np
import pytest

from XBrainLab.backend.application.dataset_split_preview import (
    DatasetSplitContextRequest,
    DatasetSplitPreviewPublisher,
    DatasetSplitPreviewRequest,
)
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.application.service import ApplicationService
from XBrainLab.backend.dataset.dataset import Dataset
from XBrainLab.backend.dataset.epochs import (
    Epochs,
    mark_xbrainlab_raw_event_source_epochs,
)
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.splitting.allocation import DatasetGenerator
from XBrainLab.backend.splitting.specification import DatasetSplitSpecification
from XBrainLab.backend.study import Study


class _EpochData:
    def __init__(self) -> None:
        self.label_map = {"left": 0, "right": 1}
        self.data = list(range(12))

    def get_subject_map(self) -> dict[str, list[int]]:
        return {"S01": list(range(6)), "S02": list(range(6, 12))}

    def get_session_map(self) -> dict[str, list[int]]:
        return {"session-1": list(range(12))}

    def get_data_length(self) -> int:
        return len(self.data)


class _EpochDataWithTrialGroups(_EpochData):
    def __init__(self, trial_groups: object) -> None:
        super().__init__()
        self._trial_groups = trial_groups

    def get_trial_group_list(self) -> object:
        return self._trial_groups


class _DatasetState:
    def __init__(self, epoch_data: Any | None) -> None:
        self.epoch_data = epoch_data
        self.read_count = 0

    def get_epoch_data(self) -> Any | None:
        self.read_count += 1
        return self.epoch_data


def _unexpected_generation(_config):
    pytest.fail("Reading split choices must not start dataset generation.")


def _view(generation: int = 4, *, usable: bool = True) -> SimpleNamespace:
    return SimpleNamespace(generation=generation, usable=usable)


def _specification() -> DatasetSplitSpecification:
    return DatasetSplitSpecification.from_payload(
        {
            "train_type": "Full Data",
            "is_cross_validation": True,
            "val_splitters": [
                {
                    "split_type": "By Trial",
                    "split_unit": "Ratio",
                    "value": "0.2",
                    "is_option": True,
                }
            ],
            "test_splitters": [
                {
                    "split_type": "By Trial",
                    "split_unit": "K Fold",
                    "value": "2",
                    "is_option": True,
                }
            ],
        }
    )


def _real_epoch_data() -> Epochs:
    trial_count = 10
    info = mne.create_info(ch_names=["C3", "C4"], sfreq=20, ch_types="eeg")
    events = np.column_stack(
        (
            np.arange(trial_count, dtype=int) * 20,
            np.zeros(trial_count, dtype=int),
            np.tile([0, 1], trial_count // 2),
        )
    )
    mne_epochs = mne.EpochsArray(
        np.zeros((trial_count, 2, 8)),
        info,
        events=events,
        event_id={"left": 0, "right": 1},
        tmin=0,
        verbose=False,
    )
    raw = Raw("sub-01_ses-01_task-preview-epo.fif", mne_epochs)
    raw.set_subject_name("01")
    raw.set_session_name("01")
    mark_xbrainlab_raw_event_source_epochs(raw)
    return Epochs([raw])


class _BlockingDatasetGenerator(DatasetGenerator):
    def __init__(self, *args: Any, started: threading.Event, release: threading.Event):
        super().__init__(*args)
        self._started = started
        self._release = release

    def generate(self) -> list[Dataset]:
        self._started.set()
        if not self._release.wait(timeout=1.0):
            raise TimeoutError("Timed out waiting to continue the preview")
        if self.interrupted:
            raise KeyboardInterrupt
        return super().generate()


class _CompletingDatasetGenerator(DatasetGenerator):
    def __init__(self, *args: Any, on_complete: Callable[[], None]):
        super().__init__(*args)
        self._on_complete = on_complete

    def generate(self) -> list[Dataset]:
        datasets = super().generate()
        self._on_complete()
        return datasets


def test_context_publication_contains_only_detached_split_choices() -> None:
    dataset = _DatasetState(_EpochData())
    publisher = DatasetSplitPreviewPublisher(
        dataset=dataset,
        generator_factory=_unexpected_generation,
        get_publication=lambda: _view(),
    )

    publication = publisher.publish_context(
        DatasetSplitContextRequest(publication_generation=4)
    )

    assert publication.generation == 4
    assert publication.context.epoch_available is True
    assert publication.context.subject_count == 2
    assert publication.context.session_count == 1
    assert publication.context.label_count == 2
    assert publication.context.trial_count == 12
    assert not hasattr(publication.context, "epoch_data")


@pytest.mark.parametrize(
    ("trial_groups", "expected_count"),
    [
        (["trial-a", "trial-a", "trial-b"], 2),
        (np.asarray(["trial-a", "trial-a", "trial-b"]), 2),
        ([["unhashable"]], 12),
        ("scalar-trial", 12),
        (b"scalar-trial", 12),
        (np.asarray("scalar-trial"), 12),
    ],
)
def test_context_trial_group_count_accepts_array_like_groups_and_fails_safe(
    trial_groups: object,
    expected_count: int,
) -> None:
    publisher = DatasetSplitPreviewPublisher(
        dataset=_DatasetState(_EpochDataWithTrialGroups(trial_groups)),
        generator_factory=_unexpected_generation,
        get_publication=lambda: _view(),
    )

    context = publisher.publish_context(
        DatasetSplitContextRequest(publication_generation=4)
    ).context

    assert context.trial_group_count == expected_count


def test_context_class_choices_keep_internal_keys_but_publish_real_display_names() -> (
    None
):
    epoch_data = _EpochData()
    epoch_data.get_subject_map = lambda: {7: "sub-A"}  # type: ignore[method-assign]
    epoch_data.get_session_map = lambda: {3: "session-blue"}  # type: ignore[method-assign]
    epoch_data.label_map = {2: "12 Hz"}
    publisher = DatasetSplitPreviewPublisher(
        dataset=_DatasetState(epoch_data),
        generator_factory=_unexpected_generation,
        get_publication=lambda: _view(),
    )

    context = publisher.publish_context(
        DatasetSplitContextRequest(publication_generation=4)
    ).context

    assert [(choice.value, choice.label) for choice in context.label_choices] == [
        (2, "12 Hz")
    ]


def test_context_publication_represents_missing_epochs_without_live_payload() -> None:
    publisher = DatasetSplitPreviewPublisher(
        dataset=_DatasetState(None),
        generator_factory=_unexpected_generation,
        get_publication=lambda: _view(),
    )

    publication = publisher.publish_context(
        DatasetSplitContextRequest(publication_generation=4)
    )

    assert publication.context.epoch_available is False
    assert publication.context.trial_count == 0


def test_other_study_split_does_not_invalidate_prepared_preprocessing(monkeypatch):
    from pathlib import Path

    from tests.unit.backend.application.preprocess_test_support import _minimal_raw
    from XBrainLab.backend.application import ApplicationService, PreprocessCommand
    from XBrainLab.backend.study import Study

    recording = Study()
    recording.set_loaded_data_list(
        [_minimal_raw(Path("signals.fif"))], force_update=True
    )
    other = Study()
    other.data_manager.epoch_data = _real_epoch_data()
    service = ApplicationService(recording)
    prepare = service.preprocess.prepare_filter

    def prepare_during_split(*args, **kwargs):
        prepared = prepare(*args, **kwargs)
        folds = other.get_datasets_generator(_specification().to_config()).generate()
        assert len(folds) == 2
        return prepared

    monkeypatch.setattr(service.preprocess, "prepare_filter", prepare_during_split)
    try:
        result = service.execute(
            PreprocessCommand("bandpass", low_freq=1, high_freq=30)
        )
        assert result.ok, result.message
        assert (
            "Filtering"
            in recording.preprocessed_data_list[0].get_preprocess_history()[-1]
        )
    finally:
        service.close()


def test_real_preview_success_preserves_epoch_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    epoch_data = _real_epoch_data()
    original_arrays = {
        name: getattr(epoch_data, name).copy()
        for name in ("data", "label", "subject", "session", "idx", "trial_group")
    }
    original_provenance = epoch_data.epoch_window_provenance
    publisher = DatasetSplitPreviewPublisher(
        dataset=_DatasetState(epoch_data),
        generator_factory=lambda config: DatasetGenerator(epoch_data, config),
        get_publication=lambda: _view(),
    )

    publication = publisher.publish_preview(
        DatasetSplitPreviewRequest(
            request_id="real-preview-success",
            publication_generation=4,
            specification=_specification(),
        )
    )

    assert publication.rows
    for name, original in original_arrays.items():
        np.testing.assert_array_equal(getattr(epoch_data, name), original)
    assert epoch_data.epoch_window_provenance is original_provenance


def test_real_preview_row_exposes_allocation_and_saliency_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The UI receives evidence derived from the real generated masks, not defaults."""
    epoch_data = _real_epoch_data()
    publisher = DatasetSplitPreviewPublisher(
        dataset=_DatasetState(epoch_data),
        generator_factory=lambda config: DatasetGenerator(epoch_data, config),
        get_publication=lambda: _view(),
    )

    specification = DatasetSplitSpecification.from_payload(
        {
            "train_type": "Full Data",
            "is_cross_validation": True,
            "val_splitters": [
                {
                    "split_type": "By Trial",
                    "split_unit": "Ratio",
                    "value": "0.2",
                    "is_option": True,
                }
            ],
            "test_splitters": [
                {
                    "split_type": "By Trial",
                    "split_unit": "K Fold",
                    "value": "2",
                    "is_option": True,
                }
            ],
        }
    )
    publication = publisher.publish_preview(
        DatasetSplitPreviewRequest(
            request_id="real-preview-allocation-evidence",
            publication_generation=4,
            specification=specification,
        )
    )

    row = publication.rows[0]
    assert row.test_scope_group_count > 0
    assert row.test_selected_group_count > 0
    assert row.test_requested_unit == "K Fold"
    assert row.test_requested_value == "2"
    assert row.validation_scope_group_count > 0
    assert row.validation_selected_group_count > 0
    assert row.validation_requested_unit == "Ratio"
    assert row.validation_requested_value == "0.2"
    assert row.test_missing_class_names == ()
    assert row.validation_missing_class_names == ()
    assert row.saliency_source == "test"


def test_real_preview_rejects_invalid_split_amount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    epoch_data = _real_epoch_data()
    publisher = DatasetSplitPreviewPublisher(
        dataset=_DatasetState(epoch_data),
        generator_factory=lambda config: DatasetGenerator(epoch_data, config),
        get_publication=lambda: _view(),
    )
    invalid_specification = DatasetSplitSpecification.from_payload(
        {
            "train_type": "Full Data",
            "is_cross_validation": False,
            "val_splitters": [],
            "test_splitters": [
                {
                    "split_type": "By Trial",
                    "split_unit": "Ratio",
                    "value": "invalid-ratio",
                    "is_option": True,
                }
            ],
        }
    )

    with pytest.raises(PreconditionError, match="invalid unit or amount"):
        publisher.publish_preview(
            DatasetSplitPreviewRequest(
                request_id="real-preview-failure",
                publication_generation=4,
                specification=invalid_specification,
            )
        )


def test_real_preview_rejects_the_same_mixed_trial_provenance_risk_as_train(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A receipt cannot be published for a split Train would audit-block."""
    epoch_data = _real_epoch_data()
    epoch_data.session = np.repeat([0, 1], 5)
    epoch_data.session_map = {0: "ses-0", 1: "ses-1"}
    epoch_data.epoch_window_provenance = tuple(
        replace(item, source_coordinates_verified=False)
        for item in epoch_data.get_epoch_window_provenance()
    )
    publisher = DatasetSplitPreviewPublisher(
        dataset=_DatasetState(epoch_data),
        generator_factory=lambda config: DatasetGenerator(epoch_data, config),
        get_publication=lambda: _view(),
    )
    specification = DatasetSplitSpecification.from_payload(
        {
            "train_type": "Full Data",
            "is_cross_validation": False,
            "val_splitters": [
                {
                    "split_type": "By Trial",
                    "split_unit": "Ratio",
                    "value": "0.2",
                    "is_option": True,
                }
            ],
            "test_splitters": [
                {
                    "split_type": "By Session",
                    "split_unit": "Ratio",
                    "value": "0.5",
                    "is_option": True,
                }
            ],
        }
    )

    with pytest.raises(PreconditionError, match="temporal leakage"):
        publisher.publish_preview(
            DatasetSplitPreviewRequest(
                request_id="mixed-provenance-preview",
                publication_generation=4,
                specification=specification,
            )
        )


@pytest.mark.parametrize("shutdown", [False, True], ids=["cancel", "shutdown"])
def test_real_preview_cancel_stops_generation(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, shutdown: bool
) -> None:
    study = Study()
    study.data_manager.epoch_data = _real_epoch_data()
    service = ApplicationService(study)
    request.addfinalizer(service.close)
    preview = DatasetSplitPreviewRequest(
        request_id="real-preview-cancel",
        publication_generation=service.get_view_publication().generation,
        specification=_specification(),
    )
    started = threading.Event()
    release = threading.Event()
    generators: list[DatasetGenerator] = []
    generate = DatasetGenerator.generate

    def pause_generation(generator: DatasetGenerator) -> list[Dataset]:
        generators.append(generator)
        started.set()
        if not release.wait(timeout=2.0):
            raise TimeoutError("Timed out waiting to continue the preview")
        return generate(generator)

    monkeypatch.setattr(DatasetGenerator, "generate", pause_generation)
    errors: list[BaseException] = []

    def publish() -> None:
        try:
            service.get_dataset_split_preview(preview)
        except BaseException as error:
            errors.append(error)

    worker = threading.Thread(target=publish)
    worker.start()
    try:
        assert started.wait(timeout=1.0), errors
        if shutdown:
            service.request_shutdown_fence()
        else:
            assert service.cancel_dataset_split_preview(preview.request_id)
        assert generators[0].interrupted
    finally:
        release.set()
        worker.join(timeout=1.0)

    assert worker.is_alive() is False
    assert len(errors) == 1
    assert isinstance(errors[0], PreconditionError)
    assert "cancelled" in str(errors[0]).casefold()


def test_real_preview_cancel_inside_allocator_rolls_back_generator_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation at a real allocator checkpoint rolls its transaction back."""
    epoch_data = _real_epoch_data()
    entered_allocator = threading.Event()
    release_allocator = threading.Event()
    generators: list[DatasetGenerator] = []

    def generator_factory(config: Any) -> DatasetGenerator:
        generator = DatasetGenerator(epoch_data, config)
        original_checkpoint = generator._raise_if_interrupted

        def observe_select_checkpoint() -> None:
            caller = inspect.currentframe()
            caller_name = (
                caller.f_back.f_code.co_name
                if caller is not None and caller.f_back is not None
                else None
            )
            if caller_name == "_select_non_cv_keys" and not entered_allocator.is_set():
                entered_allocator.set()
                if not release_allocator.wait(timeout=1.0):
                    raise TimeoutError("Timed out waiting to resume the allocator")
            original_checkpoint()

        monkeypatch.setattr(
            generator, "_raise_if_interrupted", observe_select_checkpoint
        )
        generators.append(generator)
        return generator

    publisher = DatasetSplitPreviewPublisher(
        dataset=_DatasetState(epoch_data),
        generator_factory=generator_factory,
        get_publication=lambda: _view(),
    )
    errors: list[BaseException] = []

    def publish() -> None:
        try:
            publisher.publish_preview(
                DatasetSplitPreviewRequest(
                    request_id="cancel-inside-allocator",
                    publication_generation=4,
                    specification=_specification(),
                )
            )
        except BaseException as error:
            errors.append(error)

    worker = threading.Thread(target=publish)
    worker.start()
    assert entered_allocator.wait(timeout=1.0)

    try:
        assert publisher.cancel_preview("cancel-inside-allocator") is True
    finally:
        release_allocator.set()
        worker.join(timeout=1.0)

    assert worker.is_alive() is False
    assert len(errors) == 1
    assert isinstance(errors[0], PreconditionError)
    assert "cancelled" in str(errors[0]).casefold()
    assert len(generators) == 1
    assert generators[0].datasets == []


def test_real_preview_does_not_publish_when_cancelled_just_after_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    epoch_data = _real_epoch_data()
    publisher: DatasetSplitPreviewPublisher | None = None

    def cancel_after_generate() -> None:
        assert publisher is not None
        assert publisher.cancel_preview("cancel-after-generation") is True

    publisher = DatasetSplitPreviewPublisher(
        dataset=_DatasetState(epoch_data),
        generator_factory=lambda config: _CompletingDatasetGenerator(
            epoch_data, config, on_complete=cancel_after_generate
        ),
        get_publication=lambda: _view(),
    )

    with pytest.raises(PreconditionError, match="cancelled"):
        publisher.publish_preview(
            DatasetSplitPreviewRequest(
                request_id="cancel-after-generation",
                publication_generation=4,
                specification=_specification(),
            )
        )


def test_preview_completion_claim_linearizes_late_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    epoch_data = _real_epoch_data()
    publisher = DatasetSplitPreviewPublisher(
        dataset=_DatasetState(epoch_data),
        generator_factory=lambda config: _CompletingDatasetGenerator(
            epoch_data, config, on_complete=lambda: None
        ),
        get_publication=lambda: _view(),
    )
    completion_retired = threading.Event()
    release = threading.Event()
    original_unregister = publisher._unregister

    def pause_after_completion_claim(request_id: str, active: Any) -> None:
        completion_retired.set()
        assert release.wait(timeout=1.0)
        original_unregister(request_id, active)

    monkeypatch.setattr(publisher, "_unregister", pause_after_completion_claim)
    outcomes: list[object] = []

    def publish() -> None:
        try:
            outcomes.append(
                publisher.publish_preview(
                    DatasetSplitPreviewRequest(
                        request_id="linearized-preview-cancel",
                        publication_generation=4,
                        specification=_specification(),
                    )
                )
            )
        except BaseException as error:
            outcomes.append(error)

    worker = threading.Thread(target=publish)
    worker.start()
    assert completion_retired.wait(timeout=1.0)
    try:
        assert publisher.cancel_preview("linearized-preview-cancel") is False
    finally:
        release.set()
        worker.join(timeout=1.0)

    assert worker.is_alive() is False
    assert len(outcomes) == 1
    assert not isinstance(outcomes[0], BaseException)


def test_stale_context_request_fails_before_reading_epoch_data() -> None:
    dataset = _DatasetState(_EpochData())
    publisher = DatasetSplitPreviewPublisher(
        dataset=dataset,
        generator_factory=_unexpected_generation,
        get_publication=lambda: _view(generation=5),
    )

    with pytest.raises(PreconditionError, match="changed"):
        publisher.publish_context(DatasetSplitContextRequest(publication_generation=4))

    assert dataset.read_count == 0


def test_generation_change_discards_preview_rows() -> None:
    publications = iter((_view(4), _view(5)))
    epoch_data = _real_epoch_data()
    publisher = DatasetSplitPreviewPublisher(
        dataset=_DatasetState(epoch_data),
        generator_factory=lambda config: DatasetGenerator(epoch_data, config),
        get_publication=lambda: next(publications),
    )

    with pytest.raises(PreconditionError, match="changed"):
        publisher.publish_preview(
            DatasetSplitPreviewRequest(
                request_id="preview-stale",
                publication_generation=4,
                specification=_specification(),
            )
        )


def test_duplicate_active_preview_request_id_is_rejected() -> None:
    started = threading.Event()
    release = threading.Event()
    epoch_data = _real_epoch_data()

    publisher = DatasetSplitPreviewPublisher(
        dataset=_DatasetState(epoch_data),
        generator_factory=lambda config: _BlockingDatasetGenerator(
            epoch_data,
            config,
            started=started,
            release=release,
        ),
        get_publication=lambda: _view(),
    )
    request = DatasetSplitPreviewRequest(
        request_id="preview-duplicate",
        publication_generation=4,
        specification=_specification(),
    )
    worker = threading.Thread(target=lambda: publisher.publish_preview(request))
    worker.start()
    assert started.wait(timeout=1.0)

    try:
        with pytest.raises(PreconditionError, match="already active"):
            publisher.publish_preview(request)
    finally:
        release.set()
        worker.join(timeout=1.0)
