"""Study facade and TrainingManager integration contracts.

Covers: Study.generate_plan, train, stop_training,
clean cascade, append plan, saliency propagation, and error paths. The tests
construct facade state directly; they are not product-workflow evidence.
"""

from pathlib import Path
from unittest.mock import MagicMock

import mne
import numpy as np
import pytest
import torch

from scripts.validation.training_evidence_fixture import verify_real_training_artifacts
from XBrainLab.backend.dataset.dataset import Dataset
from XBrainLab.backend.dataset.epochs import Epochs
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.model_base.EEGNet import EEGNet
from XBrainLab.backend.model_base.SCCNet import SCCNet
from XBrainLab.backend.splitting.config import DataSplittingConfig
from XBrainLab.backend.splitting.options import TrainingType
from XBrainLab.backend.study import Study
from XBrainLab.backend.training.model_holder import ModelHolder
from XBrainLab.backend.training.option import TrainingEvaluation, TrainingOption
from XBrainLab.backend.training.record import TrainRecordKey
from XBrainLab.backend.training.trainer import Trainer


def _make_tiny_dataset():
    n_trials, n_channels, n_samples, n_classes = 12, 4, 168, 2
    rng = np.random.default_rng(0)
    X = rng.standard_normal((n_trials, n_channels, n_samples)).astype(np.float32)
    y = np.arange(n_trials, dtype=int) % n_classes
    events = np.column_stack(
        (np.arange(n_trials), np.zeros(n_trials, dtype=int), y),
    )
    info = mne.create_info(
        [f"EEG-{index}" for index in range(n_channels)],
        sfreq=128,
        ch_types="eeg",
    )
    mne_epochs = mne.EpochsArray(
        X,
        info,
        events=events,
        event_id={f"class-{index}": index for index in range(n_classes)},
        verbose=False,
    )
    epoch_data = Epochs([Raw("tiny-study-epo.fif", mne_epochs)])
    config = DataSplittingConfig(TrainingType.FULL, False, [], [])
    dataset = Dataset(epoch_data, config)
    dataset.set_name("tiny-study")
    dataset.train_mask[:8] = True
    dataset.val_mask[8:10] = True
    dataset.test_mask[10:] = True
    dataset.remaining_mask[:] = False

    masks = np.stack((dataset.train_mask, dataset.val_mask, dataset.test_mask))
    np.testing.assert_array_equal(masks.sum(axis=0), np.ones(n_trials))
    return dataset


def _make_option(tmp_path, epoch=1, repeat=1):
    return TrainingOption(
        output_dir=str(tmp_path / "training-output"),
        optim=torch.optim.Adam,
        optim_params={},
        use_cpu=True,
        gpu_idx=None,
        epoch=epoch,
        bs=2,
        lr=0.001,
        checkpoint_epoch=1,
        evaluation_option=TrainingEvaluation.VAL_ACC,
        repeat_num=repeat,
    )


def _configured_study(tmp_path, model=EEGNet, *, folds=1, epoch=1, repeat=1):
    study = Study()
    study.data_manager.datasets = [_make_tiny_dataset() for _ in range(folds)]
    study.training_manager.apply_configuration(
        training_option=_make_option(tmp_path, epoch, repeat),
        model_holder=ModelHolder(model, {}),
    )
    return study


class TestStudyGeneratePlan:
    @pytest.mark.parametrize("force_update", [True, False])
    def test_generate_plan_replaces_trainer_with_ordered_folds(
        self, tmp_path, force_update
    ):
        study = Study()
        datasets = [_make_tiny_dataset() for _ in range(3)]
        study.data_manager.datasets = list(datasets)
        previous = Trainer([])
        study.training_manager.trainer = previous
        holder = ModelHolder(EEGNet, {})
        option = _make_option(tmp_path, epoch=2)
        study.training_manager.apply_configuration(
            training_option=option, model_holder=holder
        )

        if not force_update:
            with pytest.raises(ValueError, match="clean_trainer"):
                study.generate_plan()
            assert study.trainer is previous
            assert previous.get_training_plan_holders() == []
            study.clean_trainer()

        study.generate_plan(force_update=force_update)

        trainer = study.trainer
        assert trainer is not None and trainer is not previous
        plans = trainer.get_training_plan_holders()
        assert [plan.dataset for plan in plans] == datasets
        for plan in plans:
            assert plan.model_holder is not holder
            assert plan.model_holder.target_model is EEGNet
            assert plan.option.epoch == option.epoch
            assert plan.saliency_params == {}

    @pytest.mark.parametrize(
        ("missing", "message"),
        [
            ("dataset", "No valid dataset"),
            ("training_option", "training option"),
            ("model_holder", "model holder"),
        ],
    )
    def test_missing_input(self, tmp_path, missing, message):
        study = Study()
        if missing != "dataset":
            study.data_manager.datasets = [_make_tiny_dataset()]
        options = {
            "training_option": _make_option(tmp_path),
            "model_holder": ModelHolder(EEGNet, {}),
        }
        options.pop(missing, None)
        study.training_manager.apply_configuration(**options)
        with pytest.raises(ValueError, match=message):
            study.generate_plan()


@pytest.mark.parametrize(
    ("model", "epochs", "repeat", "folds"),
    [(EEGNet, 2, 1, 1), (SCCNet, 1, 1, 1), (EEGNet, 1, 2, 1), (EEGNet, 1, 1, 2)],
)
def test_study_trains_all_folds_and_repetitions(tmp_path, model, epochs, repeat, folds):
    study = _configured_study(tmp_path, model, folds=folds, epoch=epochs, repeat=repeat)
    study.generate_plan(force_update=True)
    assert study.trainer is not None
    assert study.training_manager.has_trainer()
    study.trainer.job()
    plans = study.trainer.get_training_plan_holders()
    assert len(plans) == folds
    for plan in plans:
        assert len(plan.train_record_list) == repeat
        for record in plan.train_record_list:
            verify_real_training_artifacts(Path(record.target_path))
            assert len(record.train[TrainRecordKey.LOSS]) == epochs
            assert set(record.evaluation_records) == {"training", "validation", "test"}
            for split, evaluation in record.evaluation_records.items():
                assert evaluation.evaluation_split == split


class TestAppendPlan:
    """Study.generate_plan(append=True) adds to existing trainer."""

    def test_append_doubles_plans(self, tmp_path):
        study = _configured_study(tmp_path, folds=2)
        study.generate_plan(force_update=True)
        first_round = study.trainer.get_training_plan_holders()
        assert len(first_round) == 2
        first_round_ids = {holder.training_round_id for holder in first_round}
        assert len(first_round_ids) == 1
        first_round_id = next(iter(first_round_ids))
        assert first_round_id
        study.generate_plan(append=True)
        both_rounds = study.trainer.get_training_plan_holders()
        assert len(both_rounds) == 4
        assert {holder.training_round_id for holder in both_rounds[:2]} == {
            first_round_id
        }
        second_round_ids = {holder.training_round_id for holder in both_rounds[2:]}
        assert len(second_round_ids) == 1
        second_round_id = next(iter(second_round_ids))
        assert second_round_id
        assert second_round_id != first_round_id


@pytest.mark.parametrize(
    ("clean", "args"),
    [
        (Study.clean_trainer, ()),
        (Study.clean_datasets, ()),
        (Study.clean_raw_data, ()),
        (Study.set_loaded_data_list, ([],)),
    ],
)
def test_clean_cascades_to_existing_trainer(clean, args):
    study = Study()
    previous = Trainer([])
    study.training_manager.trainer = previous
    with pytest.raises(ValueError, match="already been done"):
        study.clean_trainer(force_update=False)
    assert study.trainer is previous
    clean(study, *args, force_update=True)
    assert study.trainer is None


class TestStopTraining:
    """Study.stop_training delegates to TrainingManager."""

    def test_stop_delegates_to_trainer(self):
        study = Study()
        trainer = MagicMock()
        trainer.stop.return_value = True
        study.training_manager.trainer = trainer

        assert study.stop_training() is True
        trainer.stop.assert_called_once_with(wait_timeout=None)

    def test_stop_no_trainer_raises(self):
        study = Study()
        with pytest.raises(ValueError, match="No valid trainer"):
            study.stop_training()


class TestIsTraining:
    def test_false_when_no_trainer(self):
        study = Study()
        assert study.is_training() is False

    def test_delegates_to_trainer(self):
        study = Study()
        study.training_manager.trainer = MagicMock()
        study.trainer.is_running.return_value = True
        assert study.is_training() is True


def test_saliency_settings_reach_existing_plan_holders(tmp_path):
    study = _configured_study(tmp_path)
    study.generate_plan(force_update=True)
    assert study.trainer is not None and study.training_manager.has_trainer()
    params = {
        "SmoothGrad": {"nt_samples": 5},
        "SmoothGrad_Squared": {"nt_samples": 5},
        "VarGrad": {"nt_samples": 5},
    }
    study.visualization_state_service.set_saliency_params(params)

    assert study.training_manager.get_saliency_params() == params
    for plan in study.trainer.get_training_plan_holders():
        assert plan.saliency_params == params
