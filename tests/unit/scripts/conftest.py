"""Fixtures for exercising the command-line development tools."""

from pathlib import Path

import pytest


@pytest.fixture
def child_test_project(tmp_path: Path) -> Path:
    """Give generated child tests their own collection root, including across drives."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    return tmp_path


@pytest.fixture
def recording_replaced_on_read(tmp_path, monkeypatch):
    def make_fixture(read_number=2, replacement=b"other"):
        original = b"first"
        cached = tmp_path / "recording.edf"
        cached.write_bytes(original)
        newer = tmp_path / "replacement.edf"
        newer.write_bytes(replacement)
        open_path = Path.open
        reads = 0

        def open_recording(path, mode="r", *args, **kwargs):
            nonlocal reads
            if path == cached and mode == "rb":
                reads += 1
                if reads == read_number:
                    newer.replace(cached)
            return open_path(path, mode, *args, **kwargs)

        monkeypatch.setattr(Path, "open", open_recording)
        return cached, original, replacement

    return make_fixture
