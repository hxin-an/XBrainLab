import mne
import numpy as np
import pytest

from tests.unit.backend.recording_fixtures import _generate_mne, _set_event
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.exceptions import DataMismatchError
from XBrainLab.backend.load_data.data_loader import RawDataLoader
from XBrainLab.backend.study import Study


def test_raw_data_loader():
    raw = Raw("tests/0.fif", _generate_mne(500, ["Fp1", "Fp2", "F3", "F4"], "eeg"))
    assert len(RawDataLoader()) == 0
    assert RawDataLoader([raw])[0] is raw
    _set_event(raw)
    assert len(RawDataLoader([raw])) == 1


def test_raw_data_loader_validate():
    with pytest.raises(ValueError):
        RawDataLoader().validate()


def _generate_epoch(name, raw_mne, duration):
    events = np.array([[1, 0, 1], [2, 0, 2], [3, 0, 3], [4, 0, 4]])
    event_id = {"a": 1, "b": 2, "c": 3, "d": 4}
    return Raw(
        f"tests/{name}.fif",
        mne.Epochs(
            raw_mne,
            events,
            event_id,
            tmin=0,
            tmax=duration,
            baseline=None,
            preload=True,
        ),
    )


def test_apply_rechecks_all_recordings_before_replacing_study():
    raw = Raw("original.fif", _generate_mne(500, ["C3", "C4"], "eeg"))
    study = Study()
    loader = RawDataLoader([raw])
    loader.apply(study)
    loader.extend([Raw("swapped.fif", _generate_mne(500, ["C4", "C3"], "eeg"))])
    with pytest.raises(DataMismatchError, match="channel names or order"):
        loader.apply(study, force_update=True)
    assert study.loaded_data_list == [raw]
    assert study.preprocessed_data_list == [raw]


def test_raw_data_loader_allows_mixed_sampling_rates_before_resampling() -> None:
    raw_100_hz = Raw(
        "tests/raw-100.fif",
        _generate_mne(100, ["Fp1", "Fp2", "F3", "F4"], "eeg"),
    )
    raw_256_hz = Raw(
        "tests/raw-256.fif",
        _generate_mne(256, ["Fp1", "Fp2", "F3", "F4"], "eeg"),
    )

    loader = RawDataLoader([raw_100_hz])
    loader.append(raw_256_hz)

    assert [item.get_sfreq() for item in loader] == [100.0, 256.0]


def test_raw_data_loader_append_error():
    raw_mne = _generate_mne(500, ["Fp1", "Fp2", "F3", "F4"], "eeg")
    raw_1 = _generate_epoch("1", raw_mne, 0.1)

    _set_event(raw_1)

    raw_miss_channel = _generate_epoch(
        "mc", _generate_mne(500, ["Fp1", "Fp2", "F3"], "eeg"), 0.1
    )
    raw_miss_sf = _generate_epoch(
        "ms", _generate_mne(5, ["Fp1", "Fp2", "F3", "F4"], "eeg"), 0.1
    )
    raw_miss_duration = _generate_epoch("ms", raw_mne, 0.2)
    raw_miss_type = Raw("test/mt.fif", raw_mne)

    raw_data_loader = RawDataLoader()
    raw_data_loader.append(raw_1)

    assert len(raw_data_loader) == 1

    with pytest.raises(DataMismatchError, match=r".*channel numbers inconsistent.*"):
        raw_data_loader.append(raw_miss_channel)

    with pytest.raises(DataMismatchError, match=r".*sample frequency inconsistent.*"):
        raw_data_loader.append(raw_miss_sf)

    with pytest.raises(DataMismatchError, match=r".*type inconsistent.*"):
        raw_data_loader.append(raw_miss_type)

    with pytest.raises(DataMismatchError, match=r".*duration inconsistent.*"):
        raw_data_loader.append(raw_miss_duration)
    assert len(raw_data_loader) == 1
    assert raw_data_loader[0] is raw_1


def test_raw_data_loader_rejects_swapped_channel_identity() -> None:
    reference = Raw(
        "tests/reference.fif",
        _generate_mne(500, ["C3", "C4"], "eeg"),
    )
    swapped = Raw(
        "tests/swapped.fif",
        _generate_mne(500, ["C4", "C3"], "eeg"),
    )

    loader = RawDataLoader([reference])

    with pytest.raises(DataMismatchError, match="channel names or order"):
        loader.append(swapped)


def test_raw_data_loader_rejects_changed_channel_types() -> None:
    reference = Raw(
        "tests/reference.fif",
        _generate_mne(500, ["C3", "EOG"], ["eeg", "eog"]),
    )
    changed_type = Raw(
        "tests/changed-type.fif",
        _generate_mne(500, ["C3", "EOG"], ["eeg", "eeg"]),
    )

    loader = RawDataLoader([reference])

    with pytest.raises(DataMismatchError, match="channel types"):
        loader.append(changed_type)


def test_apply_detaches_study_membership_from_the_loader():
    raw_mne = _generate_mne(500, ["Fp1", "Fp2", "F3", "F4"], "eeg")
    raw = Raw("test/mt.fif", raw_mne)
    _set_event(raw)

    lab = Study()
    loader = RawDataLoader([raw])
    loader.apply(lab)
    loader.clear()
    assert len(lab.loaded_data_list) == 1
    assert lab.loaded_data_list[0] is raw


def test_epoch_validation_does_not_materialize_waveforms(monkeypatch):
    raw_mne = _generate_mne(500, ["C3", "C4"], "eeg")
    pair = [_generate_epoch(name, raw_mne, 0.1) for name in ("a", "b")]

    def reject_read(*args, **kwargs):
        pytest.fail("Loading EEG samples to read epoch length")

    monkeypatch.setattr(mne.BaseEpochs, "get_data", reject_read)
    assert len(RawDataLoader(pair)) == 2
    assert pair[0].get_epoch_duration() == 51
