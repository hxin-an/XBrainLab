import io
from contextlib import nullcontext

import numpy as np
import pytest
import scipy.io

from XBrainLab.backend.load_data.label_loader import load_label_file


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1\n2 3\n4 5\n", [1, 2, 3, 4, 5]),
        ("1 2 invalid 3", [1, 2, 3]),
        ("", []),
    ],
    ids=["line-boundaries", "non-integers", "empty"],
)
def test_txt_integer_sequence(tmp_path, text, expected):
    path = tmp_path / "labels.txt"
    path.write_text(text, encoding="utf-8")
    labels = load_label_file(str(path))
    assert labels.shape == (len(expected),)
    assert labels.tolist() == expected
    if expected:
        assert labels.dtype.kind in {"i", "u"}


def test_missing_label_file_is_rejected():
    with pytest.raises(FileNotFoundError, match=r"File not found: non_existent\.txt"):
        load_label_file("non_existent.txt")


def test_unsupported_label_format_is_rejected(tmp_path):
    path = tmp_path / "labels.xyz"
    path.write_text("1,2,3", encoding="utf-8")

    with pytest.raises(ValueError, match=r"Unsupported file format"):
        load_label_file(str(path))


@pytest.mark.parametrize(
    ("variables", "options", "expected"),
    [
        ({"aaa_meta": [[999]], "classlabel": [[1], [2], [3]]}, {}, [1, 2, 3]),
        (
            {"classlabel": [9, 9, 9], "target": [1, 2, 1]},
            {"label_field": "target"},
            [1, 2, 1],
        ),
        (
            {"classlabel": [1, 2, 1], "cue_onset": [100, 250, 400]},
            {"label_field": "classlabel", "anchor": "cue_onset"},
            [[100, 0, 1], [250, 0, 2], [400, 0, 1]],
        ),
    ],
    ids=["label-preference", "reviewed-variable", "sample-anchor"],
)
def test_mat_label_selection(tmp_path, variables, options, expected):
    path = tmp_path / "labels.mat"
    scipy.io.savemat(str(path), variables)
    labels = load_label_file(str(path), **options)
    np.testing.assert_array_equal(labels, np.array(expected, dtype=np.int32))


@pytest.mark.parametrize(
    ("duration_field", "duration_values"),
    [
        ("cue_duration", np.array([50, 75])),
        ("offset", np.array([150, 325])),
    ],
    ids=("duration", "end-anchor"),
)
def test_mat_reviewed_duration_is_returned_as_sample_interval(
    tmp_path,
    duration_field,
    duration_values,
):
    path = tmp_path / "labels.mat"
    scipy.io.savemat(
        str(path),
        {
            "classlabel": np.array([1, 2]),
            "cue_onset": np.array([100, 250]),
            duration_field: duration_values,
        },
    )

    events = load_label_file(
        str(path),
        label_field="classlabel",
        anchor="cue_onset",
        duration_field=duration_field,
    )

    assert events == [
        {"onset": 100, "duration": 50, "label": 1},
        {"onset": 250, "duration": 75, "label": 2},
    ]


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (np.array([[1], [2], [3]]), np.array([1, 2, 3], dtype=np.int32)),
        (np.array([[4, 5, 6]]), np.array([4, 5, 6], dtype=np.int32)),
        (
            np.array([[0, 0, 1], [100, 0, 2], [200, 0, 3]]),
            np.array([1, 2, 3], dtype=np.int32),
        ),
        (
            np.array([[1, 2], [3, 4], [5, 6]]),
            np.array([1, 2, 3, 4, 5, 6], dtype=np.int32),
        ),
        (np.array([10, 20, 30]), np.array([10, 20, 30], dtype=np.int32)),
        (np.arange(24).reshape(2, 3, 4), np.arange(24, dtype=np.int32)),
    ],
    ids=(
        "column-vector",
        "row-vector",
        "mne-events",
        "nonstandard-matrix",
        "flat-vector",
        "higher-dimensional",
    ),
)
def test_mat_shapes_normalize_to_integer_label_sequence(tmp_path, data, expected):
    path = tmp_path / "labels.mat"
    scipy.io.savemat(str(path), {"y": data})

    labels = load_label_file(str(path))

    np.testing.assert_array_equal(labels, expected)
    assert labels.dtype == np.dtype(np.int32)


def test_mat_without_data_variables_is_rejected(tmp_path):
    path = tmp_path / "empty.mat"
    scipy.io.savemat(str(path), {})

    with pytest.raises(ValueError, match=r"No variables"):
        load_label_file(str(path))


@pytest.mark.parametrize(
    ("filename", "content", "options", "expected"),
    [
        (
            "events.csv",
            "onset,label,duration\n1.0,EventA,0.5\n2.0,EventB,0.8\n",
            {},
            [
                {"onset": 1.0, "label": "EventA", "duration": 0.5},
                {"onset": 2.0, "label": "EventB", "duration": 0.8},
            ],
        ),
        (
            "events.csv",
            "time,trial_type\n0.5,Left\n1.5,Right\n",
            {},
            [
                {"onset": 0.5, "label": "Left", "duration": 0.0},
                {"onset": 1.5, "label": "Right", "duration": 0.0},
            ],
        ),
        (
            "events.tsv",
            "latency\ttype\n0.1\tA\n0.2\tB\n",
            {},
            [
                {"onset": 0.1, "label": "A", "duration": 0.0},
                {"onset": 0.2, "label": "B", "duration": 0.0},
            ],
        ),
        (
            "events.tsv",
            "sample\ttrial_type\tignored\n128\tleft\tnoise\n256\tright\tnoise\n",
            {"label_field": "trial_type", "anchor": "sample"},
            [
                {"onset": 128, "label": "left", "duration": 0.0},
                {"onset": 256, "label": "right", "duration": 0.0},
            ],
        ),
        (
            "events.tsv",
            "onset\tduration\tTrial_Type\n0.5\t0.3\t0.0\n1.0\t0.4\t1.0\n1.5\t0.5\t001\n",
            {
                "label_field": "trial_type",
                "anchor": "onset",
                "duration_field": "duration",
            },
            [
                {"onset": 0.5, "label": "0.0", "duration": 0.3},
                {"onset": 1.0, "label": "1.0", "duration": 0.4},
                {"onset": 1.5, "label": "001", "duration": 0.5},
            ],
        ),
    ],
    ids=(
        "csv-onset-duration",
        "csv-time-default-duration",
        "tsv-latency-type",
        "tsv-reviewed-columns",
        "tsv-reviewed-category-lexemes",
    ),
)
def test_timestamp_events(tmp_path, filename, content, options, expected):
    path = tmp_path / filename
    path.write_text(content, encoding="utf-8")

    assert load_label_file(str(path), **options) == expected


@pytest.mark.parametrize(
    ("filename", "content", "expected"),
    [
        ("labels.csv", "label\n1\n2\n3\n", np.array([1, 2, 3])),
        ("labels.csv", "values\n10\n20\n30\n", np.array([10, 20, 30])),
        ("labels.csv", "col_a,col_b\n1,100\n2,200\n3,300\n", np.array([1, 2, 3])),
        ("labels.tsv", "label\n5\n6\n7\n", np.array([5, 6, 7])),
    ],
    ids=(
        "label-column",
        "single-column",
        "first-of-multiple-columns",
        "tsv-label-column",
    ),
)
def test_without_timing_returns_one_label_sequence(
    tmp_path, filename, content, expected
):
    path = tmp_path / filename
    path.write_text(content, encoding="utf-8")

    labels = load_label_file(str(path))

    np.testing.assert_array_equal(labels, expected)


def test_non_seekable_csv_preserves_reviewed_category_lexemes() -> None:
    source = _NonSeekableBytesIO(
        b"onset,duration,Label\n0.5,0.3,001\n1.0,0.4,None\n1.5,0.5,#N/A\n"
    )

    events = load_label_file(
        "events.csv",
        label_field="label",
        anchor="onset",
        duration_field="duration",
        resource_reader=_StreamResourceReader(source),
    )

    assert events == [
        {"onset": 0.5, "label": "001", "duration": 0.3},
        {"onset": 1.0, "label": "None", "duration": 0.4},
        {"onset": 1.5, "label": "#N/A", "duration": 0.5},
    ]


class _NonSeekableBytesIO(io.BytesIO):
    def seekable(self) -> bool:
        return False

    def tell(self) -> int:
        raise OSError("stream is not seekable")

    def seek(self, *_args) -> int:
        raise OSError("stream is not seekable")


class _StreamResourceReader:
    def __init__(self, source: io.BytesIO) -> None:
        self.source = source

    def open_binary(self, _path: str, *, purpose: str):
        del purpose
        return nullcontext(self.source)
