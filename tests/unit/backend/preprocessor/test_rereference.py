import mne
import numpy as np
import pytest

from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.preprocessor import Rereference


@pytest.mark.parametrize(
    "reference,description", [("average", "Average"), (["Cz"], "Channels: ['Cz']")]
)
def test_rereference_subtracts_selected_reference_from_every_channel(
    reference, description
):
    info = mne.create_info(["Fz", "Cz", "Pz"], sfreq=100, ch_types="eeg")
    samples = np.array([[1.0, 3.0, 8.0], [2.0, -4.0, 3.0], [0.0, 5.0, 7.0]])
    raw = Raw("reference.fif", mne.io.RawArray(samples.copy(), info))
    result = Rereference([raw]).data_preprocess(ref_channels=reference)[0]
    expected_reference = samples.mean(axis=0) if reference == "average" else samples[1]
    np.testing.assert_allclose(
        result.get_mne().get_data(), samples - expected_reference
    )
    np.testing.assert_array_equal(raw.get_mne().get_data(), samples)
    assert description in result.get_preprocess_history()[-1]
