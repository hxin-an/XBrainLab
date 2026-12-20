"""Detached dataset-splitting context and preview publication contracts."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import mne
import numpy as np
import pytest

from tests.split_data import split_epochs
from XBrainLab.backend.application.capabilities import build_capability_policy
from XBrainLab.backend.application.dataset_split_preview import (
    DatasetSplitContextRequest,
    DatasetSplitPreviewPublisher,
    DatasetSplitPreviewRequest,
)
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.application.service import ApplicationService
from XBrainLab.backend.application.state import ApplicationStateSnapshot
from XBrainLab.backend.application.view_publication import ApplicationViewPublication
from XBrainLab.backend.dataset.epochs import (
    Epochs,
    mark_xbrainlab_raw_event_source_epochs,
)
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.splitting.allocation import DatasetGenerator
from XBrainLab.backend.splitting.specification import DatasetSplitSpecification
from XBrainLab.backend.study import Study


def _unexpected_generation(_config):
    pytest.fail("Reading split choices must not start dataset generation.")


def _view(generation: int = 4) -> ApplicationViewPublication:
    state = ApplicationStateSnapshot.empty()
    return ApplicationViewPublication(generation, state, build_capability_policy(state))


def _specification(
    test_type: str = "By Trial",
    unit: str = "K Fold",
    value: str = "2",
    *,
    validation: bool = True,
) -> DatasetSplitSpecification:
    return DatasetSplitSpecification.from_payload(
        {
            "train_type": "Full Data",
            "is_cross_validation": unit == "K Fold",
            "val_splitters": [
                {"split_type": "By Trial", "split_unit": "Ratio", "value": "0.2"}
            ]
            if validation
            else [],
            "test_splitters": [
                {"split_type": test_type, "split_unit": unit, "value": value}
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


def _context(epochs):
    publisher = DatasetSplitPreviewPublisher(
        get_epoch_data=lambda: epochs,
        generator_factory=_unexpected_generation,
        get_publication=_view,
    )
    return publisher.publish_context(
        DatasetSplitContextRequest(publication_generation=4)
    )


def _preview(epochs, request_id, specification, *, get_publication=_view):
    publisher = DatasetSplitPreviewPublisher(
        get_epoch_data=lambda: epochs,
        generator_factory=lambda config: DatasetGenerator(epochs, config),
        get_publication=get_publication,
    )
    return publisher.publish_preview(
        DatasetSplitPreviewRequest(
            request_id=request_id,
            publication_generation=4,
            specification=specification,
        )
    )


def test_context_publication_contains_only_detached_split_choices(monkeypatch) -> None:
    epochs = split_epochs(stride=64)
    epochs.subject[6:] = 1
    epochs.subject_map[1] = "S02"
    epochs.trial_group[6:] = [6, 6, 7, 7, 7, 8]
    read_groups = epochs.get_trial_group_list
    reads = 0

    def groups():
        nonlocal reads
        reads += 1
        return read_groups()

    monkeypatch.setattr(epochs, "get_trial_group_list", groups)
    publication = _context(epochs)

    assert publication.generation == 4
    assert publication.context.epoch_available is True
    assert publication.context.subject_count == 2
    assert publication.context.session_count == 1
    assert publication.context.label_count == 2
    assert publication.context.trial_count == 12
    assert publication.context.trial_group_count == 9
    assert publication.context.minimum_subject_trial_group_count == 3
    assert publication.context.minimum_subject_session_count == 1
    assert reads == 1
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
    monkeypatch,
) -> None:
    epochs = split_epochs(stride=64)
    monkeypatch.setattr(epochs, "get_trial_group_list", lambda: trial_groups)
    context = _context(epochs).context

    assert context.trial_group_count == expected_count


def test_context_class_choices_keep_internal_keys_but_publish_real_display_names() -> (
    None
):
    epoch_data = _real_epoch_data()
    epoch_data.label_map = {2: "12 Hz"}
    context = _context(epoch_data).context

    assert [(choice.value, choice.label) for choice in context.label_choices] == [
        (2, "12 Hz")
    ]


def test_context_publication_represents_missing_epochs_without_live_payload() -> None:
    publication = _context(None)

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
    prepare = service.preprocess.prepare

    def prepare_during_split(*args, **kwargs):
        prepared = prepare(*args, **kwargs)
        folds = other.get_datasets_generator(_specification().to_config()).generate()
        assert len(folds) == 2
        return prepared

    monkeypatch.setattr(service.preprocess, "prepare", prepare_during_split)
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


def test_real_preview_success_preserves_epoch_data() -> None:
    epoch_data = _real_epoch_data()
    original_arrays = {
        name: getattr(epoch_data, name).copy()
        for name in ("data", "label", "subject", "session", "idx", "trial_group")
    }
    original_provenance = epoch_data.epoch_window_provenance

    publication = _preview(epoch_data, "real-preview-success", _specification())

    assert publication.rows
    for name, original in original_arrays.items():
        np.testing.assert_array_equal(getattr(epoch_data, name), original)
    assert epoch_data.epoch_window_provenance is original_provenance


@pytest.mark.parametrize("aliases", [False, True])
def test_real_preview_row_exposes_allocation_and_saliency_evidence(
    aliases: bool,
) -> None:
    epoch_data = _real_epoch_data()
    specification = _specification()
    if aliases:
        # The same grouping must use the original scope even with mixed spellings.
        rule = replace(
            specification.test_splitters[0], split_type="TRIAL", split_unit="KFOLD"
        )
        specification = replace(specification, test_splitters=(rule,))
    publication = _preview(
        epoch_data, "real-preview-allocation-evidence", specification
    )

    row = publication.rows[0]
    assert row.test_scope_group_count > 0
    assert row.test_selected_group_count > 0
    assert row.test_requested_unit == "K Fold"
    assert row.test_requested_value == "2"
    assert row.validation_scope_group_count == row.test_scope_group_count == 10
    assert row.validation_selected_group_count > 0
    assert row.validation_requested_unit == "Ratio"
    assert row.validation_requested_value == "0.2"
    assert row.test_missing_class_names == ()
    assert row.validation_missing_class_names == ()
    assert row.saliency_source == "test"

    # One-shot row iterators must not pass type checks and then disappear.
    with pytest.raises(ValueError, match="truncated_count"):
        replace(
            publication.receipt,
            rows=iter(publication.rows),
            truncated_count=len(publication.rows),
            train_count=0,
        )

    names = ["rest"]
    rows = [replace(row, test_missing_class_names=names)]
    receipt = replace(publication.receipt, rows=rows, total_count=1)
    rows.clear()
    names.clear()
    payload = receipt.summary_payload()
    payload["rows"][0]["test_missing_class_names"].clear()
    assert receipt.rows[0].test_missing_class_names == ("rest",)
    assert receipt.summary_payload()["rows"][0]["test_missing_class_names"] == ["rest"]


def test_real_preview_rejects_invalid_split_amount() -> None:
    epoch_data = _real_epoch_data()
    invalid_specification = _specification(
        unit="Ratio", value="invalid-ratio", validation=False
    )

    with pytest.raises(PreconditionError, match="invalid unit or amount"):
        _preview(epoch_data, "real-preview-failure", invalid_specification)


def test_real_preview_rejects_the_same_mixed_trial_provenance_risk_as_train() -> None:
    """A receipt cannot be published for a split Train would audit-block."""
    epoch_data = _real_epoch_data()
    epoch_data.session = np.repeat([0, 1], 5)
    epoch_data.session_map = {0: "ses-0", 1: "ses-1"}
    epoch_data.epoch_window_provenance = tuple(
        replace(item, source_coordinates_verified=False)
        for item in epoch_data.get_epoch_window_provenance()
    )
    specification = _specification("By Session", "Ratio", "0.5")

    with pytest.raises(PreconditionError, match="temporal leakage"):
        _preview(epoch_data, "mixed-provenance-preview", specification)


@pytest.mark.parametrize(
    "phase", ["cancel", "shutdown", "allocator", "generated", "retired", "duplicate"]
)
def test_preview_cancellation_and_completion_boundaries(monkeypatch, request, phase):
    """Pause the real generator before, during or after allocation and publication."""
    study = Study()
    study.data_manager.epoch_data = _real_epoch_data()
    service = ApplicationService(study)
    request.addfinalizer(service.close)
    preview = DatasetSplitPreviewRequest(
        request_id=f"preview-{phase}",
        publication_generation=service.get_view_publication().generation,
        specification=_specification(),
    )
    entered, release = threading.Event(), threading.Event()
    generators = []
    generate = DatasetGenerator.generate

    def pause():
        entered.set()
        assert release.wait(timeout=3)

    def observe(generator):
        generators.append(generator)
        if phase in {"cancel", "shutdown", "duplicate"}:
            pause()
        datasets = generate(generator)
        if phase == "generated":
            pause()
        return datasets

    monkeypatch.setattr(DatasetGenerator, "generate", observe)
    if phase == "allocator":
        select = DatasetGenerator._select_non_cv_keys

        def pause_selection(*args, **kwargs):
            pause()
            return select(*args, **kwargs)

        monkeypatch.setattr(DatasetGenerator, "_select_non_cv_keys", pause_selection)
    if phase == "retired":
        publisher = service.dataset_split_preview
        retire = publisher._retire

        def pause_after_claim(active):
            claimed = retire(active)
            if claimed:
                pause()
            return claimed

        monkeypatch.setattr(publisher, "_retire", pause_after_claim)

    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(service.get_dataset_split_preview, preview)
        try:
            assert entered.wait(timeout=2)
            if phase == "duplicate":
                with pytest.raises(PreconditionError, match="busy"):
                    service.get_dataset_split_preview(preview)
                with pytest.raises(PreconditionError, match="already active"):
                    service.dataset_split_preview.publish_preview(preview)
            elif phase == "shutdown":
                service.request_shutdown_fence()
            else:
                assert service.cancel_dataset_split_preview(preview.request_id) is (
                    phase != "retired"
                )
            assert len(generators) == 1
            assert generators[0].interrupted is (phase not in {"retired", "duplicate"})
        finally:
            release.set()

        if phase in {"duplicate", "retired"}:
            assert result.result(timeout=2).rows
        else:
            with pytest.raises(PreconditionError, match="cancelled"):
                result.result(timeout=2)
            if phase == "allocator":
                assert generators[0].datasets == []


def test_stale_context_request_fails_before_reading_epoch_data() -> None:
    publisher = DatasetSplitPreviewPublisher(
        get_epoch_data=lambda: pytest.fail("A stale request read the current epoch"),
        generator_factory=_unexpected_generation,
        get_publication=lambda: _view(generation=5),
    )

    with pytest.raises(PreconditionError, match="changed"):
        publisher.publish_context(DatasetSplitContextRequest(publication_generation=4))


def test_generation_change_discards_preview_rows() -> None:
    publications = iter((_view(4), _view(5)))
    epoch_data = _real_epoch_data()

    with pytest.raises(PreconditionError, match="changed"):
        _preview(
            epoch_data,
            "preview-stale",
            _specification(),
            get_publication=lambda: next(publications),
        )
