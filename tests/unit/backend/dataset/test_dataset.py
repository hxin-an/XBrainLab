import numpy as np
import pytest

from tests.unit.backend.recording_fixtures import (
    block_size,
    epochs,  # noqa: F401
    n_class,
    n_trial,
    preprocessed_data_list,  # noqa: F401
    session_list,
)
from XBrainLab.backend.dataset.dataset import Dataset
from XBrainLab.backend.splitting.config import DataSplittingConfig
from XBrainLab.backend.splitting.options import TrainingType


def test_dataset(
    epochs,  # noqa: F811
):
    config = DataSplittingConfig(TrainingType.IND, False, [], [])
    dataset = Dataset(epochs, config)

    assert dataset.get_epoch_data() == epochs
    assert dataset.get_name() == ""

    dataset.set_name("test")
    assert dataset.get_name() == "test"

    assert dataset.get_train_len() == 0
    assert dataset.get_val_len() == 0
    assert dataset.get_test_len() == 0


def test_dataset_set_test_mask(
    epochs,  # noqa: F811
):
    config = DataSplittingConfig(TrainingType.IND, False, [], [])
    dataset = Dataset(epochs, config)
    mask = np.zeros(epochs.get_data_length(), dtype=bool)

    total = epochs.get_data_length()
    # set test
    mask[:3] = True
    dataset.set_test(mask)

    # set val
    mask[3:9] = True
    dataset.set_val(mask)
    # set train
    dataset.set_remaining_to_train()

    assert dataset.get_train_len() == (total - 9)
    assert dataset.get_val_len() == 6
    assert dataset.get_test_len() == 3


def test_dataset_resource_fingerprint_revision_tracks_split_mutations(
    epochs,  # noqa: F811
):
    config = DataSplittingConfig(TrainingType.IND, False, [], [])
    dataset = Dataset(epochs, config)
    mask = np.zeros(epochs.get_data_length(), dtype=bool)
    mask[:3] = True
    expected_revision = dataset.get_resource_fingerprint_revision()

    for mutate in (
        lambda: dataset.set_test(mask),
        lambda: dataset.set_val(mask),
        dataset.set_remaining_to_train,
        lambda: dataset.set_name("revised"),
    ):
        mutate()
        expected_revision += 1
        assert dataset.get_resource_fingerprint_revision() == expected_revision


def test_dataset_keeps_its_fold_scope_when_caller_reuses_the_mask(
    epochs,  # noqa: F811
):
    config = DataSplittingConfig(TrainingType.IND, False, [], [])
    scope = epochs.pick_subject_mask_by_idx(0)
    expected = scope.copy()
    dataset = Dataset(epochs, config, scope=scope)
    scope[:] = True
    dataset.set_remaining_to_train()
    np.testing.assert_array_equal(dataset.train_mask, expected)


subject_count = block_size * len(session_list)


def test_dataset_get_data(
    epochs,  # noqa: F811
):
    config = DataSplittingConfig(TrainingType.IND, False, [], [])
    dataset = Dataset(epochs, config)
    mask = np.zeros(epochs.get_data_length(), dtype=bool)
    mask[:subject_count] = True
    dataset.set_test(mask)

    mask &= False
    mask[subject_count : subject_count * 2] = True
    dataset.set_val(mask)

    dataset.set_remaining_to_train()

    expected_labels = np.tile(np.arange(n_class).repeat(n_trial), len(session_list))
    for mask, subject in (
        (dataset.train_mask, 3),
        (dataset.val_mask, 2),
        (dataset.test_mask, 1),
    ):
        assert (epochs.get_data()[mask] // 100000 == subject).all()
        np.testing.assert_array_equal(
            epochs.get_label_list_by_mask(mask), expected_labels
        )


@pytest.mark.parametrize("partition", ["test", "val"])
def test_reject_broadcast_mask_before_changing_fold(epochs, partition):  # noqa: F811
    dataset = Dataset(epochs, DataSplittingConfig(TrainingType.IND, False, [], []))
    revision = dataset.get_resource_fingerprint_revision()
    assign = dataset.set_test if partition == "test" else dataset.set_val
    with pytest.raises(ValueError, match="boolean mask"):
        assign(np.array([True]))
    assert dataset.remaining_mask.all()
    assert dataset.get_resource_fingerprint_revision() == revision
