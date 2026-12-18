import logging
import warnings
from unittest.mock import call, patch

import mne
import numpy as np
import pytest

from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.exceptions import FileCorruptedError
from XBrainLab.backend.load_data.raw_data_loader import (
    load_bdf_file,
    load_brainvision_file,
    load_cnt_file,
    load_edf_file,
    load_fif_file,
    load_gdf_file,
    load_raw_data,
    load_set_file,
)


def _raw(names, types=None, *, sfreq=100.0):
    data = np.arange(len(names) * 100, dtype=float).reshape(-1, 100) * 1e-6
    return mne.io.RawArray(
        data,
        mne.create_info(names, sfreq=sfreq, ch_types=types or "eeg"),
        verbose="ERROR",
    )


def _epochs():
    return mne.EpochsArray(
        np.zeros((2, 1, 20)),
        mne.create_info(["Cz"], sfreq=100.0, ch_types="eeg"),
        events=np.array([[0, 0, 1], [30, 0, 1]]),
        event_id={"event": 1},
        verbose="ERROR",
    )


def test_real_fif_loader_retains_lazy_source_dependency(tmp_path) -> None:
    """Characterize the source-file lifetime required by prepared imports."""
    path = tmp_path / "subject01_raw.fif"
    source = _raw(["Cz"])
    source.save(path, overwrite=True, verbose="ERROR")

    loaded = load_raw_data(str(path))

    assert isinstance(loaded, Raw)
    recording = loaded.get_mne()
    assert isinstance(recording, mne.io.BaseRaw)
    assert recording.preload is False
    assert str(path) in {str(item) for item in recording.filenames}


def test_real_epochs_fif_fallback_is_debug_not_warning(
    tmp_path,
    capture_product_logs,
) -> None:
    """MNE-native epoched FIF support must not warn while probing Raw first."""
    path = tmp_path / "subject01_epo.fif"
    epochs = _epochs()
    epochs.save(path, overwrite=True, verbose="ERROR")

    with (
        mne.utils.use_log_level("WARNING"),
        warnings.catch_warnings(record=True) as caught_warnings,
    ):
        warnings.simplefilter("always")
        with capture_product_logs(level=logging.DEBUG) as caplog:
            loaded = load_fif_file(str(path))

    assert isinstance(loaded, Raw)
    assert isinstance(loaded.get_mne(), mne.BaseEpochs)
    assert any(
        "does not conform to MNE naming conventions" in str(item.message)
        for item in caught_warnings
    )
    messages = [record.getMessage() for record in caplog.records]
    assert any("Failed to load FIF as Raw" in message for message in messages)
    assert not any(record.levelno >= logging.WARNING for record in caplog.records)


def test_set_epochs_probe_is_debug_not_warning(capture_product_logs) -> None:
    """An expected EEGLAB raw-reader rejection must stay diagnostic-only."""
    epochs = _epochs()
    with (
        patch(
            "mne.io.read_raw_eeglab",
            side_effect=ValueError("not continuous raw"),
        ),
        patch(
            "mne.io.read_epochs_eeglab",
            return_value=epochs,
        ),
        capture_product_logs(level=logging.DEBUG) as caplog,
    ):
        loaded = load_set_file("epoched.set")

    assert isinstance(loaded, Raw)
    assert loaded.get_mne() is epochs
    messages = [record.getMessage() for record in caplog.records]
    assert any(
        "Failed to load as Raw; trying epochs" in message for message in messages
    )
    assert not any(record.levelno >= logging.WARNING for record in caplog.records)


def _duplicate_channel_reader(source):
    def fake_read(*args, **kwargs):
        warnings.warn(
            "Channel names are not unique, found duplicates for: {'EEG'}. "
            "Applying running numbers for duplicates.",
            RuntimeWarning,
            stacklevel=1,
        )
        return source

    return fake_read


class TestRawDataLoaderUnit:
    def test_load_gdf_logs_duplicate_channel_signal(self, capture_product_logs):
        """Surface a warning when MNE auto-renames duplicate names."""
        source = _raw(["EEG-Fz", "EEG-0", "EEG-1", "EEG-Cz"])

        with (
            patch.object(
                mne.io, "read_raw_gdf", side_effect=_duplicate_channel_reader(source)
            ),
            warnings.catch_warnings(record=True) as caught_warnings,
            capture_product_logs(level=logging.WARNING) as caplog,
        ):
            warnings.simplefilter("always")
            result = load_gdf_file("dummy.gdf")

        assert isinstance(result, Raw)
        assert result.get_mne() is source
        assert [
            record.getMessage() for record in caplog.records
        ] == result.get_runtime_signals()
        assert "dummy.gdf" in result.get_runtime_signals()[0]
        assert (
            "auto-renaming duplicate channel names" in result.get_runtime_signals()[0]
        )
        assert result.get_runtime_detail("gdf_duplicate_channel_names") is not None
        assert result.get_gdf_duplicate_channel_detail() == {
            "kind": "gdf_duplicate_channel_names",
            "filepath": "dummy.gdf",
            "generated_bases": ["EEG"],
            "generated_channels": ["EEG-0", "EEG-1"],
            "message": result.get_runtime_signals()[0],
        }
        assert any(
            "Channel names are not unique" in str(caught_warning.message)
            for caught_warning in caught_warnings
        )

    @pytest.mark.parametrize(
        "pattern",
        ["known", "changed_name", "swapped_order", "missing_channel"],
    )
    def test_load_gdf_normalizes_only_exact_graz_2a_channel_pattern(
        self,
        pattern,
        capture_product_logs,
    ):
        """Restore only known labels, preserving waveforms and channel order."""
        ch_names = [
            "EEG-Fz",
            "EEG-0",
            "EEG-1",
            "EEG-2",
            "EEG-3",
            "EEG-4",
            "EEG-5",
            "EEG-C3",
            "EEG-6",
            "EEG-Cz",
            "EEG-7",
            "EEG-C4",
            "EEG-8",
            "EEG-9",
            "EEG-10",
            "EEG-11",
            "EEG-12",
            "EEG-13",
            "EEG-14",
            "EEG-Pz",
            "EEG-15",
            "EEG-16",
            "EOG-left",
            "EOG-central",
            "EOG-right",
        ]
        canonical_names = [
            "EEG-Fz",
            "EEG-FC3",
            "EEG-FC1",
            "EEG-FCz",
            "EEG-FC2",
            "EEG-FC4",
            "EEG-C5",
            "EEG-C3",
            "EEG-C1",
            "EEG-Cz",
            "EEG-C2",
            "EEG-C4",
            "EEG-C6",
            "EEG-CP3",
            "EEG-CP1",
            "EEG-CPz",
            "EEG-CP2",
            "EEG-CP4",
            "EEG-P1",
            "EEG-Pz",
            "EEG-P2",
            "EEG-POz",
            "EOG-left",
            "EOG-central",
            "EOG-right",
        ]
        if pattern == "changed_name":
            ch_names[0] = "EEG-Fpz"
        elif pattern == "swapped_order":
            ch_names[1], ch_names[2] = ch_names[2], ch_names[1]
        elif pattern == "missing_channel":
            ch_names.pop()

        # Distinct rows detect channel reordering as well as waveform mutation.
        source = _raw(
            ch_names,
            ["eog" if name.startswith("EOG") else "eeg" for name in ch_names],
            sfreq=250.0,
        )
        original_names = source.ch_names.copy()
        original_waveform = np.copy(source.get_data())
        original_types = source.get_channel_types()

        with (
            patch(
                "mne.io.read_raw_gdf",
                side_effect=_duplicate_channel_reader(source),
            ) as reader,
            warnings.catch_warnings(record=True) as caught_warnings,
            capture_product_logs(level=logging.INFO) as caplog,
        ):
            warnings.simplefilter("always")
            result = load_gdf_file("A01T.gdf")

        reader.assert_called_once_with("A01T.gdf", preload=False)
        assert isinstance(result, Raw)
        loaded = result.get_mne()
        assert loaded is source
        np.testing.assert_array_equal(loaded.get_data(), original_waveform)
        assert loaded.get_channel_types() == original_types
        assert loaded.info["sfreq"] == 250.0
        detail = result.get_gdf_duplicate_channel_detail()
        assert detail is not None
        assert detail["kind"] == "gdf_duplicate_channel_names"
        assert detail["filepath"] == "A01T.gdf"
        assert detail["generated_bases"] == ["EEG"]
        assert "EEG-0" in detail["generated_channels"]
        duplicate_warning = any(
            "Channel names are not unique" in str(caught_warning.message)
            for caught_warning in caught_warnings
        )
        if pattern == "known":
            assert loaded.ch_names == canonical_names
            assert result.get_runtime_signals() == []
            assert detail["resolved"] is True
            assert detail["normalization_name"] == "graz_2a_canonical_22"
            assert detail["normalized_channels"] == [
                normalized
                for original, normalized in zip(
                    original_names, canonical_names, strict=True
                )
                if original != normalized
            ]
            assert not duplicate_warning
            assert [
                record.levelno
                for record in caplog.records
                if record.getMessage() == detail["message"]
            ] == [logging.INFO]
            assert not any(
                record.levelno >= logging.WARNING for record in caplog.records
            )
        else:
            assert loaded.ch_names == original_names
            assert not detail.get("resolved", False)
            assert "normalization_name" not in detail
            assert "normalized_channels" not in detail
            assert result.get_runtime_signals() == [detail["message"]]
            assert "auto-renaming duplicate channel names" in detail["message"]
            assert duplicate_warning
            assert [
                record.levelno
                for record in caplog.records
                if record.getMessage() == detail["message"]
            ] == [logging.WARNING]

    _continuous_formats = (
        (load_bdf_file, "read_raw_bdf", "bdf"),
        (load_cnt_file, "read_raw_cnt", "cnt"),
        (load_brainvision_file, "read_raw_brainvision", "vhdr"),
    )
    _edf = (load_edf_file, "read_raw_edf", "edf")
    _fif = (load_fif_file, "read_raw_fif", "fif")
    _gdf = (load_gdf_file, "read_raw_gdf", "gdf")

    @pytest.mark.parametrize(
        ("loader", "reader_name", "extension"), _continuous_formats
    )
    def test_lazy_reader_import_failure_has_file_context(
        self, loader, reader_name, extension
    ):
        class UnavailableReaders:
            def __getattr__(self, name):
                raise ImportError(f"cannot import {name}")

        filename = f"unavailable.{extension}"
        with (
            patch.object(mne, "io", UnavailableReaders()),
            pytest.raises(FileCorruptedError) as raised,
        ):
            loader(filename)

        assert isinstance(raised.value.__cause__, ImportError)
        assert reader_name in str(raised.value)
        assert filename in str(raised.value)

    @pytest.mark.parametrize(
        ("loader", "reader_name", "extension"),
        [*_continuous_formats, _fif, _gdf],
    )
    def test_format_loader_wraps_reader_result(self, loader, reader_name, extension):
        filename = f"recording.{extension}"
        source = _raw(["Cz"])
        with patch.object(mne.io, reader_name, return_value=source) as reader:
            result = loader(filename)

        assert isinstance(result, Raw)
        assert result.get_mne() is source
        reader.assert_called_once_with(filename, preload=False)

    @pytest.mark.parametrize(
        ("loader", "reader_name", "extension"),
        [*_continuous_formats, _edf, _gdf],
    )
    def test_format_loader_translates_reader_failure(
        self, loader, reader_name, extension
    ):
        filename = f"broken.{extension}"
        reader_error = RuntimeError("corrupted payload")
        with (
            patch.object(mne.io, reader_name, side_effect=reader_error),
            pytest.raises(FileCorruptedError) as raised,
        ):
            loader(filename)

        assert raised.value.__cause__ is reader_error
        assert filename in str(raised.value)
        assert "corrupted payload" in str(raised.value)

    @pytest.mark.parametrize(
        ("loader", "reader_name", "extension"),
        [*_continuous_formats, _edf, _fif],
    )
    def test_format_loader_preserves_empty_reader_result(
        self, loader, reader_name, extension
    ):
        with patch.object(mne.io, reader_name, return_value=None):
            assert loader(f"empty.{extension}") is None

    def test_load_edf_applies_inferred_types_without_renaming_channels(self):
        preserved_raw = _raw(["EOG horizontal", "Marker"])
        waveform = np.copy(preserved_raw.get_data())
        inferred_raw = _raw(["horizontal", "Marker"], ["eog", "eeg"])
        with (
            patch.object(
                mne.io, "read_raw_edf", side_effect=[preserved_raw, inferred_raw]
            ) as reader,
            patch.object(inferred_raw, "close", wraps=inferred_raw.close) as close,
        ):
            result = load_edf_file("recording.edf")

        assert isinstance(result, Raw)
        assert result.get_mne() is preserved_raw
        assert reader.call_args_list == [
            call("recording.edf", preload=False),
            call(
                "recording.edf",
                preload=False,
                infer_types=True,
                verbose="ERROR",
            ),
        ]
        close.assert_called_once_with()
        assert preserved_raw.ch_names == ["EOG horizontal", "Marker"]
        assert preserved_raw.get_channel_types() == ["eog", "eeg"]
        np.testing.assert_array_equal(preserved_raw.get_data(), waveform)
        assert result.get_runtime_detail("edf_channel_type_inference") == {
            "status": "applied",
            "method": "mne_edf_infer_types",
            "channel_names_preserved": True,
            "inferred_channel_types": {
                "EOG horizontal": "eog",
                "Marker": "eeg",
            },
            "recognized_prefix_channels": ["EOG horizontal"],
            "defaulted_to_eeg_channels": ["Marker"],
            "claim_boundary": (
                "Channels without an MNE-recognized EDF type prefix retain the "
                "reader's default EEG type; XBrainLab does not guess from names."
            ),
        }

    @pytest.mark.parametrize("probe", ["wrong count", "unavailable"])
    def test_edf_inference_failure_preserves_reader_types(
        self, probe, capture_product_logs, monkeypatch
    ):
        data = _raw(["EOG horizontal", "Marker"], ["eog", "eeg"])
        closed = []
        if probe == "wrong count":
            inference = _raw(["horizontal"])
            monkeypatch.setattr(inference, "close", lambda: closed.append(True))
            reason = "MNE EDF type inference returned a different channel count."
        else:
            inference = ValueError("cannot infer")
            reason = "ValueError: cannot infer"
        with (
            patch.object(mne.io, "read_raw_edf", side_effect=[data, inference]),
            capture_product_logs(level=logging.WARNING) as log,
        ):
            loaded = load_edf_file("recording.edf")
        assert isinstance(loaded, Raw)
        if probe == "wrong count":
            assert closed == [True]
        assert loaded.get_mne() is data
        assert data.ch_names == ["EOG horizontal", "Marker"]
        assert data.get_channel_types() == ["eog", "eeg"]
        detail = loaded.get_runtime_detail("edf_channel_type_inference")
        assert detail is not None
        assert detail["status"] == "unavailable"
        assert detail["reason"] == reason
        assert detail["recognized_prefix_channels"] == []
        assert detail["defaulted_to_eeg_channels"] == ["Marker"]
        assert detail["inferred_channel_types"] == {
            "EOG horizontal": "eog",
            "Marker": "eeg",
        }
        assert any(
            "inference was unavailable" in record.getMessage() for record in log.records
        )

    @pytest.mark.parametrize(
        "raw_error",
        [TypeError("not raw"), ValueError("not raw")],
        ids=("type-error", "value-error"),
    )
    @pytest.mark.parametrize(
        ("path", "load", "raw_reader", "epochs_reader", "raw_kwargs", "epochs_kwargs"),
        [
            (
                "epochs.fif",
                load_fif_file,
                "mne.io.read_raw_fif",
                "mne.read_epochs",
                {"preload": False},
                {"preload": False},
            ),
            (
                "epochs.set",
                load_set_file,
                "mne.io.read_raw_eeglab",
                "mne.io.read_epochs_eeglab",
                {"uint16_codec": "latin1", "preload": False},
                {"uint16_codec": "latin1"},
            ),
        ],
        ids=("fif", "set"),
    )
    def test_load_falls_back_to_epochs(
        self,
        raw_error,
        path,
        load,
        raw_reader,
        epochs_reader,
        raw_kwargs,
        epochs_kwargs,
    ):
        epochs = _epochs()
        with (
            patch(raw_reader, side_effect=raw_error) as read_raw,
            patch(epochs_reader, return_value=epochs) as read_epochs,
        ):
            result = load(path)

        assert result.get_mne() is epochs
        read_raw.assert_called_once_with(path, **raw_kwargs)
        read_epochs.assert_called_once_with(path, **epochs_kwargs)

    @patch("mne.io.read_raw_eeglab")
    def test_load_set_raw_success(self, mock_read_eeglab):
        """Test successful SET loading as Raw."""
        source = _raw(["Cz"])
        mock_read_eeglab.return_value = source

        result = load_set_file("dummy.set")

        mock_read_eeglab.assert_called_once_with(
            "dummy.set", uint16_codec="latin1", preload=False
        )
        assert isinstance(result, Raw)
        assert result.get_mne() is source

    @pytest.mark.parametrize(
        "raw_error",
        [TypeError("not raw"), ValueError("not raw")],
        ids=("type-error", "value-error"),
    )
    @pytest.mark.parametrize(
        ("path", "load", "raw_reader", "epochs_reader", "prefix"),
        [
            (
                "broken.fif",
                load_fif_file,
                "mne.io.read_raw_fif",
                "mne.read_epochs",
                "Failed to load FIF",
            ),
            (
                "broken.set",
                load_set_file,
                "mne.io.read_raw_eeglab",
                "mne.io.read_epochs_eeglab",
                "Failed to load",
            ),
        ],
        ids=("fif", "set"),
    )
    def test_failure_from_both_readers(
        self, raw_error, path, load, raw_reader, epochs_reader, prefix
    ):
        epochs_error = RuntimeError("epochs unreadable")
        with (
            patch(raw_reader, side_effect=raw_error),
            patch(epochs_reader, side_effect=epochs_error),
            pytest.raises(FileCorruptedError) as raised,
        ):
            load(path)

        assert path in str(raised.value)
        if isinstance(raw_error, TypeError):
            assert f"{prefix} as Epochs: epochs unreadable" in str(raised.value)
            assert raised.value.__cause__ is epochs_error
        else:
            assert f"{prefix} as Raw or Epochs: not raw" in str(raised.value)
            assert raised.value.__cause__ is raw_error

    def test_load_raw_data_rejects_empty_reader_result(self, tmp_path):
        path = tmp_path / "recording.edf"
        path.touch()
        with (
            patch.object(mne.io, "read_raw_edf", return_value=None),
            pytest.raises(ValueError) as raised,
        ):
            load_raw_data(str(path))
        assert str(raised.value) == f"Failed to load raw data from {path}"


@pytest.mark.parametrize("filename", ["absent.fif", "unsupported.xyz", "broken.fif.gz"])
def test_read_recording_reports_missing_unknown_and_unreadable_sources(
    tmp_path, filename
):
    from XBrainLab.backend.exceptions import FileCorruptedError, UnsupportedFormatError
    from XBrainLab.backend.load_data.raw_data_loader import read_recording

    path = tmp_path / filename
    if filename == "absent.fif":
        expected = FileNotFoundError
    else:
        path.write_bytes(b"invalid recording")
        expected = (
            UnsupportedFormatError if filename.endswith(".xyz") else FileCorruptedError
        )
    with pytest.raises(expected):
        read_recording(str(path))
