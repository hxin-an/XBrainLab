"""Deterministic semantic oracle for the tiny train/evaluate pipeline.

This test proves event-to-class preservation, split integrity, held-out output
alignment, finite numerics, and real artifact persistence. The semantic oracle
uses controlled domain masks with known class-balanced members; it does not
exercise split allocation. Synthetic outcomes are deliberately not evidence of
scientific model accuracy.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from itertools import combinations
from pathlib import Path

import mne
import numpy as np
import pytest
import torch
from sklearn.metrics import cohen_kappa_score, roc_auc_score

from scripts.validation.capture_artifacts import publication_io_path
from XBrainLab.backend.dataset.dataset import Dataset
from XBrainLab.backend.dataset.epochs import Epochs
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.model_base.EEGNet import EEGNet
from XBrainLab.backend.splitting.allocation import DatasetGenerator
from XBrainLab.backend.splitting.config import DataSplitter, DataSplittingConfig
from XBrainLab.backend.splitting.options import SplitByType, SplitUnit, TrainingType
from XBrainLab.backend.training.evaluator import Evaluator
from XBrainLab.backend.training.model_holder import ModelHolder
from XBrainLab.backend.training.option import TrainingEvaluation, TrainingOption
from XBrainLab.backend.training.record import RecordKey, TrainRecordKey
from XBrainLab.backend.training.record.artifact_store import load_model_state_dict
from XBrainLab.backend.training.state import TrainingOutcomeState
from XBrainLab.backend.training.trainer import Trainer
from XBrainLab.backend.training.training_plan import TrainingPlanHolder

SOURCE_EVENT_CODES = {
    "left-hand imagery": 11,
    "right-hand imagery": 42,
}
EVENT_TO_CLASS = {
    "left-hand imagery": 0,
    "right-hand imagery": 1,
}
EXPECTED_CLASSES = np.asarray([0, 1] * 6, dtype=int)


def _build_oracle_epochs(tmp_path: Path) -> Epochs:
    """Build deterministic EEG where each source event has explicit semantics."""
    sfreq = 64.0
    sample_count = 96
    times = np.arange(sample_count, dtype=np.float32) / sfreq
    data = np.empty((len(EXPECTED_CLASSES), 4, sample_count), dtype=np.float32)

    for trial_index, class_index in enumerate(EXPECTED_CLASSES):
        frequency = 8.0 if class_index == 0 else 14.0
        semantic_wave = np.sin(2 * np.pi * frequency * times)
        opposite_wave = np.cos(2 * np.pi * frequency * times)
        dominant_channel = int(class_index)
        data[trial_index] = 1e-6 * np.stack(
            (
                semantic_wave if dominant_channel == 0 else 0.2 * opposite_wave,
                semantic_wave if dominant_channel == 1 else 0.2 * opposite_wave,
                0.1 * semantic_wave,
                0.1 * opposite_wave,
            ),
        )

    source_codes = np.asarray(
        [
            SOURCE_EVENT_CODES["left-hand imagery"]
            if class_index == 0
            else SOURCE_EVENT_CODES["right-hand imagery"]
            for class_index in EXPECTED_CLASSES
        ],
        dtype=int,
    )
    events = np.column_stack(
        (
            np.arange(len(EXPECTED_CLASSES)) * (sample_count + 16),
            np.zeros(len(EXPECTED_CLASSES), dtype=int),
            source_codes,
        ),
    )
    info = mne.create_info(
        ["C3", "C4", "Cz", "Pz"],
        sfreq=sfreq,
        ch_types="eeg",
    )
    mne_epochs = mne.EpochsArray(
        data,
        info,
        events=events,
        event_id=SOURCE_EVENT_CODES,
        tmin=0.0,
        verbose=False,
    )

    assert mne_epochs.event_id == SOURCE_EVENT_CODES
    np.testing.assert_array_equal(mne_epochs.events[:, 2], source_codes)

    wrapped = Raw(str(tmp_path / "deterministic-oracle-epo.fif"), mne_epochs)
    epochs = Epochs([wrapped])

    assert epochs.event_id == EVENT_TO_CLASS
    assert epochs.label_map == {0: "left-hand imagery", 1: "right-hand imagery"}
    np.testing.assert_array_equal(epochs.get_label_list(), EXPECTED_CLASSES)
    normalized_events, normalized_event_id = wrapped.get_event_list()
    assert normalized_event_id == EVENT_TO_CLASS
    np.testing.assert_array_equal(normalized_events[:, 2], EXPECTED_CLASSES)
    return epochs


def _build_controlled_oracle_split(epochs: Epochs) -> Dataset:
    """Keep known class-balanced members for the downstream semantic oracle."""
    config = DataSplittingConfig(TrainingType.FULL, False, [], [])
    dataset = Dataset(epochs, config)
    dataset.set_name("Controlled oracle")
    indices = np.arange(len(EXPECTED_CLASSES))
    dataset.set_test(indices >= 10)
    dataset.set_val((indices >= 8) & (indices < 10))
    dataset.set_remaining_to_train()
    return dataset


def _oracle_training_option(output_dir: Path) -> TrainingOption:
    return TrainingOption(
        output_dir=str(output_dir),
        optim=torch.optim.Adam,
        optim_params={},
        use_cpu=True,
        gpu_idx=None,
        epoch=1,
        bs=4,
        lr=0.001,
        checkpoint_epoch=0,
        evaluation_option=TrainingEvaluation.LAST_EPOCH,
        repeat_num=1,
        seed=1729,
    )


@pytest.mark.platform_contract
def test_individual_subject_folds_finish_and_reload_from_nested_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first checkpoint must not abort the remaining subject/fold queue."""
    source = _build_oracle_epochs(tmp_path)
    recordings = []
    for subject in ("01", "02", "03"):
        raw = Raw(str(tmp_path / f"sub-{subject}-epo.fif"), source.get_mne())
        raw.set_subject_name(subject)
        raw.set_session_name("01")
        recordings.append(raw)
    epochs = Epochs(recordings)
    config = DataSplittingConfig(
        TrainingType.IND,
        True,
        [],
        [DataSplitter(SplitByType.TRIAL, "5", SplitUnit.KFOLD, True)],
        seed=173,
    )
    datasets = DatasetGenerator(epochs, config).generate()
    assert len(datasets) == 15
    monkeypatch.chdir(tmp_path)
    output = tmp_path / ("o" * (145 - len(str(tmp_path)) - 1))
    option = _oracle_training_option(output.relative_to(tmp_path))
    holders = [
        TrainingPlanHolder(
            ModelHolder(EEGNet, {"f1": 2, "f2": 4, "d": 1}), dataset, option, {}
        )
        for dataset in datasets
    ]
    trainer = Trainer(holders)

    trainer.job()

    assert trainer.get_terminal_outcome().state is TrainingOutcomeState.COMPLETED
    assert all(holder.error is None and holder.is_finished() for holder in holders)
    for holder in holders:
        record = holder.train_record_list[0]
        assert record.target_path is not None
        directory = Path(record.target_path)
        checkpoint = directory / "Epoch-1-model"
        assert len(str(checkpoint.absolute())) + 38 > 260
        loaded = load_model_state_dict(checkpoint)
        assert loaded
        for name, value in record.model.state_dict().items():
            assert loaded[name].equal(value.cpu())
        published = publication_io_path(directory.absolute())
        manifest = published / "record"
        assert manifest.is_file()
        payload = json.loads(manifest.read_text(encoding="utf-8"))["payload"]
        assert payload["split_seed"] == 173
        assert payload["seed"] == 1729
        # Unlike glob, iterdir propagates scan errors on long Windows paths.
        entries = {path.name for path in published.iterdir()}
        assert {manifest.name, checkpoint.name} <= entries
        assert not {name for name in entries if name.casefold().endswith(".tmp")}


def _assert_finite_history(
    history: Mapping[str, Sequence[float | None]],
    keys: Sequence[str],
) -> None:
    for key in keys:
        values = history[key]
        assert len(values) == 1
        assert all(value is not None for value in values)
        assert np.isfinite(np.asarray(values, dtype=float)).all()


def test_deterministic_oracle_preserves_semantics_and_held_out_outputs(
    tmp_path: Path,
) -> None:
    """A real tiny CPU run preserves semantic truth and finite held-out outputs."""
    epochs = _build_oracle_epochs(tmp_path)
    dataset = _build_controlled_oracle_split(epochs)

    split_indices = {
        "train": set(np.flatnonzero(dataset.train_mask).tolist()),
        "validation": set(np.flatnonzero(dataset.val_mask).tolist()),
        "test": set(np.flatnonzero(dataset.test_mask).tolist()),
    }
    assert split_indices == {
        "train": set(range(8)),
        "validation": {8, 9},
        "test": {10, 11},
    }
    for left, right in combinations(split_indices.values(), 2):
        assert left.isdisjoint(right)
    assert set().union(*split_indices.values()) == set(range(len(EXPECTED_CLASSES)))

    output_root = tmp_path / "training-output"
    option = _oracle_training_option(output_root)
    plan = TrainingPlanHolder(
        ModelHolder(EEGNet, {"f1": 2, "f2": 4, "d": 1}),
        dataset,
        option,
        {},
    )
    Trainer([plan]).job()

    assert plan.error is None
    assert len(plan.train_record_list) == 1
    record = plan.train_record_list[0]
    assert record.seed == 1729
    train_loader, val_loader, test_loader = plan.get_loader(record)
    assert all(
        loader is not None
        and loader.generator is not None
        and loader.generator.initial_seed() == 1729
        for loader in (train_loader, val_loader, test_loader)
    )
    assert record.is_finished()
    _assert_finite_history(
        record.train,
        (
            RecordKey.LOSS,
            RecordKey.ACC,
            RecordKey.AUC,
            TrainRecordKey.LR,
            TrainRecordKey.TIME,
        ),
    )
    _assert_finite_history(
        record.val,
        (RecordKey.LOSS, RecordKey.ACC, RecordKey.AUC),
    )

    evaluation = record.eval_record
    assert evaluation is not None
    assert evaluation.evaluation_split == "test"
    targets = np.asarray(evaluation.label)
    logits = np.asarray(evaluation.output)
    predictions = logits.argmax(axis=1)
    test_indices = np.flatnonzero(dataset.test_mask)

    assert targets.shape == predictions.shape == (len(test_indices),)
    assert logits.shape == (len(test_indices), len(EVENT_TO_CLASS))
    np.testing.assert_array_equal(targets, EXPECTED_CLASSES[test_indices])
    assert np.isfinite(logits).all()

    scores = torch.from_numpy(logits)
    probabilities = scores.softmax(dim=1).numpy()
    assert probabilities.shape == logits.shape
    assert np.isfinite(probabilities).all()
    np.testing.assert_allclose(probabilities.sum(axis=1), 1.0, rtol=1e-6, atol=1e-6)

    accuracy = float(evaluation.get_acc())
    auc = Evaluator.compute_auc(targets, scores)
    kappa = float(cohen_kappa_score(targets, predictions))
    assert auc is not None
    assert auc == pytest.approx(roc_auc_score(targets, probabilities[:, 1]))
    assert np.isfinite(np.asarray([accuracy, auc, kappa], dtype=float)).all()
    per_class_metrics = evaluation.get_per_class_metrics()
    assert all(
        np.isfinite(float(value))
        for metrics in per_class_metrics.values()
        for value in metrics.values()
    )

    # Valid ranges are sanity checks only; no minimum score is a scientific claim.
    assert 0.0 <= accuracy <= 1.0
    assert 0.0 <= auc <= 1.0
    assert -1.0 <= kappa <= 1.0

    assert record.target_path is not None
    artifact_dir = Path(record.target_path).resolve()
    assert artifact_dir.is_relative_to(output_root.resolve())
    persisted_names = {path.name for path in artifact_dir.iterdir() if path.is_file()}
    assert {"eval", "eval.npz", "record", "record.npz"} <= persisted_names
    assert any(name.startswith("Epoch-1-model") for name in persisted_names)
