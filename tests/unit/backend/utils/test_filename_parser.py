import pytest

from XBrainLab.backend.utils.filename_parser import FilenameParser


@pytest.mark.parametrize(
    ("filename", "separator", "subject", "session", "expected"),
    [
        ("Sub01_Ses02_Task.gdf", "_", 1, 2, ("Sub01", "Ses02")),
        ("Sub01_Ses02_Task.gdf", "_", 10, 11, ("-", "-")),
        ("Sub01-Ses02.gdf", "-", 1, 2, ("Sub01", "Ses02")),
        ("Sub01__Task.gdf", "_", 0, 2, ("-", "")),
    ],
)
def test_parse_by_split(filename, separator, subject, session, expected):
    assert (
        FilenameParser.parse_by_split(filename, separator, subject, session) == expected
    )


_BIDS = r"sub-([^_]+)_ses-([^_]+)"


@pytest.mark.parametrize(
    ("filename", "pattern", "expected"),
    [
        ("sub-01_ses-02_task-rest.gdf", _BIDS, ("01", "02")),
        ("nomatch.gdf", _BIDS, ("-", "-")),
        ("sub-01.gdf", "(", ("-", "-")),
        ("sub-01.gdf", r"sub-(\d+)", ("01", "-")),
    ],
)
def test_parse_by_regex(filename, pattern, expected):
    assert FilenameParser.parse_by_regex(filename, pattern, 1, 2) == expected


@pytest.mark.parametrize(
    ("parent", "session"), [("Subject01/Session02", "Session02"), ("Subject01", "-")]
)
def test_parse_by_folder(parent, session):
    assert FilenameParser.parse_by_folder(f"/data/{parent}/data.gdf") == (
        "Subject01",
        session,
    )


@pytest.mark.parametrize(
    ("subject", "session", "expected"),
    [
        (1, 4, ("A01", "T")),
        (10, 20, ("-", "-")),
        (0, 4, ("-", "T")),
    ],
)
def test_parse_by_fixed_position(subject, session, expected):
    assert (
        FilenameParser.parse_by_fixed_position("A01T.gdf", subject, 3, session, 1)
        == expected
    )
