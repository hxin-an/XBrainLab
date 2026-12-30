import numpy as np
import pytest

from tests.unit.backend.recording_fixtures import _set_event
from XBrainLab.backend.load_data.event_loader import EventLoader


def test_event_loader_init(raw):
    _set_event(raw)
    event_loader = EventLoader(raw)

    with pytest.raises(ValueError, match=r"No label has been loaded."):
        event_loader.create_event({})

    with pytest.raises(ValueError, match=r"No label/events generated to apply."):
        event_loader.apply()


@pytest.mark.parametrize("sequence", [True, False], ids=["labels", "events"])
def test_import_preserves_timestamps_and_assigns_class_names(raw, sequence):
    loader = EventLoader(raw)
    expected = np.array([[10, 0, 1], [20, 0, 2], [30, 0, 3], [40, 0, 4]])
    if sequence:
        source = expected.copy()
        source[:, -1] = 7
        raw.set_event(source.copy(), {"stimulus": 7})
        loader.label_list = [1, 2, 3, 4]
        with pytest.raises(ValueError, match="Event name cannot be empty"):
            loader.create_event({1: ""})
        np.testing.assert_array_equal(raw.get_event_list()[0], source)
    else:
        loader.label_list = expected.copy()

    mapping = {i: f"new {i}" for i in range(1, 5)}
    loader.create_event(mapping)
    loader.apply()
    events, names = raw.get_event_list()
    np.testing.assert_array_equal(events, expected)
    assert names == {name: code for code, name in mapping.items()}


def test_create_event_inconsistent(epoch):
    event_loader = EventLoader(epoch)
    event_loader.label_list = [1]

    with pytest.raises(ValueError, match="Label count does not match"):
        event_loader.create_event({1: "new 1"})
