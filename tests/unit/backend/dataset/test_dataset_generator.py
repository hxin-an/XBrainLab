import numpy as np
import pytest

import XBrainLab.backend.dataset.epochs as epochs_module
from tests.unit.backend.recording_fixtures import (
    block_size,
    epochs,  # noqa: F401
    preprocessed_data_list,  # noqa: F401
    session_list,
    subject_list,
)
from XBrainLab.backend.dataset.epochs import Epochs
from XBrainLab.backend.splitting.allocation import DatasetGenerator
from XBrainLab.backend.splitting.audit import audit_dataset_splits
from XBrainLab.backend.splitting.config import DataSplitter, DataSplittingConfig
from XBrainLab.backend.splitting.options import (
    SplitByType,
    SplitUnit,
    TrainingType,
    ValSplitByType,
)


@pytest.mark.parametrize("cv", [False, True])
def test_individual_session_holdout(epochs, cv):  # noqa: F811
    test = (
        DataSplitter(SplitByType.SESSION, 2, SplitUnit.KFOLD)
        if cv
        else DataSplitter(SplitByType.SESSION, 1, SplitUnit.NUMBER)
    )
    validation = DataSplitter(ValSplitByType.TRIAL, 0.25, SplitUnit.RATIO)
    generator = DatasetGenerator(
        epochs, DataSplittingConfig(TrainingType.IND, cv, [validation], [test])
    )
    result = generator.generate()
    assert generator.generate() is result
    count = len(session_list) if cv else 1
    assert len(result) == len(subject_list) * count
    if cv:
        cohorts = [d.cross_validation_cohort_id for d in result]
        assert all(isinstance(c, str) and c for c in cohorts)
        assert len(set(cohorts)) == len(subject_list)
    for subject in range(len(subject_list)):
        folds = result[subject * count : (subject + 1) * count]
        if cv:
            assert len({d.cross_validation_cohort_id for d in folds}) == 1
            np.testing.assert_array_equal(
                np.sum([d.test_mask for d in folds], axis=0), epochs.subject == subject
            )
        for index, dataset in enumerate(folds):
            assert dataset.get_name() == f"Subject-{subject + 1}_{index}"
            assert set(epochs.subject[dataset.test_mask]) == {subject}
            test_sessions = set(epochs.session[dataset.test_mask])
            assert len(test_sessions) == 1
            assert not test_sessions & set(
                epochs.session[dataset.train_mask | dataset.val_mask]
            )
            assert dataset.get_test_len() == block_size
            assert dataset.get_val_len() == block_size // 4
            assert dataset.get_train_len() == block_size - block_size // 4


@pytest.mark.parametrize("cv", [False, True])
def test_full_subject_holdout(epochs, cv):  # noqa: F811
    test = (
        DataSplitter(SplitByType.SUBJECT, 3, SplitUnit.KFOLD)
        if cv
        else DataSplitter(SplitByType.SUBJECT, 1, SplitUnit.NUMBER)
    )
    validation = DataSplitter(ValSplitByType.SESSION, 1, SplitUnit.NUMBER)
    config = DataSplittingConfig(TrainingType.FULL, cv, [validation], [test])
    result = DatasetGenerator(epochs, config).generate()
    assert len(result) == (len(subject_list) if cv else 1)
    if cv:
        assert np.all(np.sum([d.test_mask for d in result], axis=0) == 1)
    for i, dataset in enumerate(result):
        assert dataset.get_name() == f"Fold_{i}"
        test_subjects = set(epochs.subject[dataset.test_mask])
        assert len(test_subjects) == 1
        assert not test_subjects & set(
            epochs.subject[dataset.train_mask | dataset.val_mask]
        )
        assert dataset.get_test_len() == block_size * len(session_list)
        assert dataset.get_val_len() == block_size * (len(subject_list) - 1)
        assert dataset.get_train_len() == block_size * (len(subject_list) - 1)
        for subject in set(epochs.subject) - test_subjects:
            assert (
                len(set(epochs.session[dataset.val_mask & (epochs.subject == subject)]))
                == 1
            )


def test_dataset_generator_trial_kfold_cross_validation_is_non_leaking(
    preprocessed_data_list,  # noqa: F811
):
    for preprocessed_data in preprocessed_data_list:
        # Trusted provenance must describe disjoint windows: this fixture
        # originally puts all six events inside one overlapping atomic group.
        source = preprocessed_data.get_mne()
        source.events[:, 0] = np.arange(len(source.events)) * len(source.times)
        epochs_module.mark_xbrainlab_raw_event_source_epochs(preprocessed_data)
    trusted_epochs = Epochs(preprocessed_data_list)
    config = DataSplittingConfig(
        TrainingType.FULL,
        True,
        [DataSplitter(ValSplitByType.TRIAL, "0.2", SplitUnit.RATIO)],
        [DataSplitter(SplitByType.TRIAL, "5", SplitUnit.KFOLD)],
    )

    datasets = DatasetGenerator(trusted_epochs, config).generate()
    audit = audit_dataset_splits(datasets, protocol="trial-wise")

    assert len(datasets) == 5
    assert audit.ok
    assert [d.get_name() for d in datasets] == [f"Fold_{i}" for i in range(5)]
    for dataset in datasets:
        masks = np.stack([dataset.train_mask, dataset.val_mask, dataset.test_mask])
        assert masks.any(axis=1).all()
        assert (masks.sum(axis=0) == 1).all()
