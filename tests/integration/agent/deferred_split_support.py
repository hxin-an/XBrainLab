"""Real deferred-split state builders shared by Assistant integration tests."""

from __future__ import annotations

from unittest.mock import MagicMock

from tests.split_data import materialized_dataset, split_epochs
from XBrainLab.backend.application import (
    ApplicationService,
    SaveDatasetSplitCommand,
    get_application_service,
)
from XBrainLab.backend.dataset.epochs import Epochs
from XBrainLab.backend.study import Study


def build_saved_split_runtime(
    study: Study,
) -> tuple[ApplicationService, Epochs]:
    """Save split intent through the command spine without creating datasets."""
    service = get_application_service(study)
    raw = MagicMock()
    raw.get_filename.return_value = "assistant-split.fif"
    raw.get_filepath.return_value = "/test-data/assistant-split.fif"
    raw.get_subject_name.return_value = "S01"
    raw.get_session_name.return_value = "001"
    raw.is_raw.return_value = True
    raw.get_mne.return_value.ch_names = ["C3", "C4"]
    epoch = split_epochs(stride=512)
    study.data_manager.loaded_data_list = [raw]
    study.data_manager.preprocessed_data_list = [raw]
    study.data_manager.epoch_data = epoch

    saved = service.execute(
        SaveDatasetSplitCommand(
            test_ratio=0.2,
            val_ratio=0.2,
            split_strategy="trial",
            training_mode="individual",
        )
    )

    assert saved.ok is True
    assert saved.state.dataset.split_spec_saved is True
    assert saved.state.active_dataset.has_saved_split is True
    assert saved.state.dataset.available is False
    assert saved.state.dataset.split_materialized is False
    assert study.datasets == []
    return service, epoch


def install_materialized_candidate(study: Study, epoch: Epochs) -> None:
    """Provide the candidate that Start Training may materialize and audit."""
    generator = MagicMock()
    generator.generate.return_value = [materialized_dataset(epoch)]
    study.get_datasets_generator = MagicMock(return_value=generator)
