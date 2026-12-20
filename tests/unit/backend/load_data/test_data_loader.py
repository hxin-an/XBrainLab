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
    def recording(rate):
        return Raw(
            f"tests/raw-{rate}.fif",
            _generate_mne(rate, ["Fp1", "Fp2", "F3", "F4"], "eeg"),
        )

    loader = RawDataLoader([recording(100)])
    loader.append(recording(256))
    assert [item.get_sfreq() for item in loader] == [100.0, 256.0]


def test_raw_data_loader_append_error():
    channels = ["Fp1", "Fp2", "F3", "F4"]
    signal = _generate_mne(500, channels, "eeg")
    reference = _generate_epoch("1", signal, 0.1)
    _set_event(reference)
    loader = RawDataLoader()
    loader.append(reference)
    assert len(loader) == 1
    missing_channel = _generate_mne(500, channels[:-1], "eeg")
    low_rate = _generate_mne(5, channels, "eeg")
    for candidate, message in [
        (_generate_epoch("mc", missing_channel, 0.1), "channel numbers"),
        (_generate_epoch("ms", low_rate, 0.1), "sample frequency"),
        (Raw("test/mt.fif", signal), "type"),
        (_generate_epoch("ms", signal, 0.2), "duration"),
    ]:
        with pytest.raises(DataMismatchError, match=f"{message} inconsistent"):
            loader.append(candidate)
        assert len(loader) == 1
        assert loader[0] is reference


@pytest.mark.parametrize(
    ("channels", "types", "other_channels", "other_types", "message"),
    [
        (["C3", "C4"], "eeg", ["C4", "C3"], "eeg", "channel names or order"),
        (["C3", "EOG"], ["eeg", "eog"], ["C3", "EOG"], ["eeg", "eeg"], "channel types"),
    ],
)
def test_raw_data_loader_rejects_changed_channel_layout(
    channels, types, other_channels, other_types, message
):
    reference = Raw("tests/reference.fif", _generate_mne(500, channels, types))
    changed = Raw("tests/changed.fif", _generate_mne(500, other_channels, other_types))
    loader = RawDataLoader([reference])
    with pytest.raises(DataMismatchError, match=message):
        loader.append(changed)
    assert loader == [reference]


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
