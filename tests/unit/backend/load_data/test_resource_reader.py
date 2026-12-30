"""Resource-admission identity regressions for Data Interpretation parsers."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.unit.backend.load_data.interpretation_fixtures import (
    admitted_reader,
    write_external_set_header,
)
from tests.unit.backend.path_assertions import (
    assert_filesystem_path_lists_equal,
    assert_filesystem_paths_equal,
)
from tests.unit.backend.resource_fixtures import stub_system_ram
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.application.resource_guard import (
    check_import_resource_preflight,
)
from XBrainLab.backend.load_data import (
    resource_reader as data_interpretation_resource_reader,
)
from XBrainLab.backend.load_data.parsed_cache import parsed_delimited_table
from XBrainLab.backend.load_data.resource_reader import (
    AdmittedResourceReader,
)
from XBrainLab.backend.utils import filesystem_identity


def _preflight(paths: list[str], monkeypatch: pytest.MonkeyPatch):
    stub_system_ram(monkeypatch)
    return check_import_resource_preflight(paths)


def _identity_stat(*, ctime_ns: int) -> SimpleNamespace:
    return SimpleNamespace(
        st_mode=0o100644,
        st_dev=11,
        st_ino=101,
        st_size=32,
        st_mtime_ns=1_700_000_000_000_000_000,
        st_ctime_ns=ctime_ns,
    )


@pytest.mark.parametrize(
    "path_ctimes, descriptor_ctimes, stable",
    [
        pytest.param((100, 100), (200, 200), True, id="distinct-stable-ntfs-channels"),
        pytest.param((100, 101), (200, 200), False, id="path-changed"),
        pytest.param((100, 100), (200, 201), False, id="handle-changed"),
    ],
)
def test_current_identity_checks_changes_within_each_observation_channel(
    tmp_path, monkeypatch, path_ctimes, descriptor_ctimes, stable
):
    monkeypatch.setattr(filesystem_identity, "_is_wsl_share_drive", lambda drive: False)
    path = tmp_path / "recording.set"
    path.write_bytes(b"x" * 32)
    path_stats = iter([_identity_stat(ctime_ns=value) for value in path_ctimes])
    descriptor_stats = iter(
        [_identity_stat(ctime_ns=value) for value in descriptor_ctimes]
    )
    monkeypatch.setattr(Path, "lstat", lambda _path: next(path_stats))
    monkeypatch.setattr(os, "fstat", lambda _descriptor: next(descriptor_stats))

    if stable:
        identity = data_interpretation_resource_reader._current_identity(path)
        assert identity.device == 11
        assert identity.inode == 101
        assert identity.ctime_ns == 200
        return

    with pytest.raises(PreconditionError) as raised:
        data_interpretation_resource_reader._current_identity(path)

    assert raised.value.diagnostics["code"] == "interpretation_resource_unavailable"


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name != "nt", reason="Uses live Win32 metadata queries")
def test_windows_share_first_read_keeps_original_file_and_rejects_replacement(
    tmp_path, monkeypatch
):
    path = tmp_path / "labels.tsv"
    path.write_bytes(b"left\n")
    # Exercise the redirector's query policy on Windows CI using real handles.
    # Only the reported creation timestamp is simulated on a normal NTFS drive.
    monkeypatch.setattr(filesystem_identity, "_is_wsl_share_drive", lambda drive: True)
    lstat = Path.lstat
    first = True

    def reported_status(entry):
        nonlocal first
        status = lstat(entry)
        if entry == path and first:
            first = False
            return SimpleNamespace(
                st_dev=status.st_dev,
                st_ino=status.st_ino,
                st_mode=status.st_mode,
                st_size=status.st_size,
                st_mtime_ns=status.st_mtime_ns,
                st_ctime_ns=status.st_ctime_ns - 10_000_000,
                st_file_attributes=status.st_file_attributes,
            )
        return status

    with monkeypatch.context() as report:
        report.setattr(Path, "lstat", reported_status)
        original = data_interpretation_resource_reader._current_identity(path)
    assert not first
    assert data_interpretation_resource_reader._current_identity(path) == original
    reader = admitted_reader([str(path)], monkeypatch)

    replacement = tmp_path / "replacement.tsv"
    replacement.write_bytes(path.read_bytes())
    os.utime(replacement, ns=(original.mtime_ns, original.mtime_ns))
    replacement.replace(path)
    changed = data_interpretation_resource_reader._current_identity(path)
    assert (changed.file_bytes, changed.content_probe_sha256) == (
        original.file_bytes,
        original.content_probe_sha256,
    )
    assert changed.inode != original.inode
    with pytest.raises(PreconditionError) as rejected:
        reader.assert_unchanged(path, purpose="BIDS events table")
    assert "inode" in rejected.value.diagnostics["changed_fields"]


def test_reader_rejects_same_size_replacement_after_admission(
    tmp_path,
    monkeypatch,
) -> None:
    path = tmp_path / "events.tsv"
    path.write_text("onset\ttrial_type\n0\tleft\n", encoding="utf-8")
    reader = admitted_reader([str(path)], monkeypatch)
    admitted_stat = path.stat()

    path.write_text("onset\ttrial_type\n0\trght\n", encoding="utf-8")
    os.utime(
        path,
        ns=(admitted_stat.st_atime_ns, admitted_stat.st_mtime_ns + 1_000_000_000),
    )

    with pytest.raises(PreconditionError) as raised:
        reader.assert_unchanged(path, purpose="BIDS events table")

    assert raised.value.diagnostics["code"] == (
        "interpretation_resource_changed_after_admission"
    )
    assert "mtime_ns" in raised.value.diagnostics["changed_fields"]


def test_guard_rejects_a_file_changed_during_parser_materialization(
    tmp_path,
    monkeypatch,
) -> None:
    path = tmp_path / "labels.csv"
    path.write_text("label\nleft\n", encoding="utf-8")
    reader = admitted_reader([str(path)], monkeypatch)

    with (
        pytest.raises(PreconditionError) as raised,
        reader.guard([path], purpose="label carrier"),
    ):
        path.write_text("label\nchanged\n", encoding="utf-8")

    assert raised.value.diagnostics["parse_started"] is True


def test_reader_content_probe_rejects_same_size_change_without_timestamp_assumption(
    tmp_path,
    monkeypatch,
) -> None:
    path = tmp_path / "participants.tsv"
    path.write_text("participant_id\nsub-01\n", encoding="utf-8")
    reader = admitted_reader([str(path)], monkeypatch)

    path.write_text("participant_id\nsub-02\n", encoding="utf-8")

    with pytest.raises(PreconditionError) as raised:
        reader.assert_unchanged(path, purpose="BIDS metadata materialization")

    assert "content_probe_sha256" in raised.value.diagnostics["changed_fields"]


def test_reader_rejects_paths_missing_from_authoritative_preflight(
    tmp_path,
    monkeypatch,
) -> None:
    admitted = tmp_path / "admitted.csv"
    missing = tmp_path / "missing.csv"
    admitted.write_text("label\n1\n", encoding="utf-8")
    missing.write_text("label\n2\n", encoding="utf-8")

    with pytest.raises(PreconditionError) as raised:
        AdmittedResourceReader.from_resource_preflight(
            [str(admitted), str(missing)],
            _preflight([str(admitted)], monkeypatch),
        )

    assert raised.value.diagnostics["code"] == "interpretation_resource_not_admitted"


def test_guard_expands_eeglab_set_to_its_admitted_external_data_file(
    tmp_path,
    monkeypatch,
) -> None:
    set_path = tmp_path / "subject.set"
    fdt_path = tmp_path / "Arbitrary-Data.FDT"
    fdt_path.write_bytes(b"\0" * (2 * 10 * 4))
    write_external_set_header(set_path, fdt_path, points=10, compressed=True)
    paths = [str(set_path), str(fdt_path)]
    reader = admitted_reader(paths, monkeypatch)

    fdt_path.write_bytes(b"1" * fdt_path.stat().st_size)

    with (
        pytest.raises(PreconditionError) as raised,
        reader.guard([set_path], purpose="embedded EEG event preview"),
    ):
        pass

    assert_filesystem_paths_equal(raised.value.diagnostics["path"], fdt_path)
    assert raised.value.diagnostics["purpose"] == "embedded EEG event preview"


def test_reader_exposes_admitted_recording_bounds_without_loading_signal_data(
    tmp_path,
    monkeypatch,
) -> None:
    import mne
    import numpy as np

    fif_path = tmp_path / "subject_raw.fif"
    raw = mne.io.RawArray(
        np.zeros((2, 10)),
        mne.create_info(["C3", "C4"], sfreq=100.0, ch_types="eeg"),
        first_samp=1000,
        verbose="ERROR",
    )
    raw.save(fif_path, overwrite=True, verbose="ERROR")
    paths = [str(fif_path)]

    reader = admitted_reader(paths, monkeypatch)
    bounds = reader.recording_bounds_for(fif_path)

    assert bounds is not None
    assert bounds.sample_count == 10
    assert bounds.sampling_frequency_hz == 100.0
    assert bounds.first_sample == 1000
    rebound = reader.with_dependent_files({})
    assert rebound.recording_bounds_for(fif_path) == bounds


def test_reader_reuses_an_admitted_canonical_path_without_resolving_again(
    tmp_path,
    monkeypatch,
) -> None:
    path = (tmp_path / "Run-A_events.tsv").resolve()
    path.write_text("onset\tvalue\n0\tleft\n", encoding="utf-8")
    reader = admitted_reader([str(path)], monkeypatch)
    original_resolve = Path.resolve
    resolve_calls = 0

    def _counted_resolve(self, *args, **kwargs):
        nonlocal resolve_calls
        resolve_calls += 1
        return original_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", _counted_resolve)

    reader.assert_unchanged(path, purpose="BIDS events table")
    reader.assert_unchanged(path, purpose="BIDS events table")

    assert resolve_calls == 0


@pytest.fixture
def admitted_table_and_replacement(tmp_path, monkeypatch):
    path = (tmp_path / "events.tsv").resolve()
    outside = (tmp_path / "outside.tsv").resolve()
    path.write_text("onset\tvalue\n0\tleft\n", encoding="utf-8")
    outside.write_text("onset\tvalue\n0\tEVIL\n", encoding="utf-8")
    reader = admitted_reader([str(path)], monkeypatch)
    return reader, path, outside


def test_reader_keeps_distinct_files_with_case_variant_names(tmp_path, monkeypatch):
    first = tmp_path / "Run.tsv"
    other = tmp_path / "run.tsv"
    first.write_bytes(b"label\nleft\n")
    if other.exists():
        # Never overwrite the admitted file through a case-insensitive alias.
        assert first.samefile(other)
        other = tmp_path / "second" / other.name
        other.parent.mkdir()
    other.write_bytes(b"label\nrest\n")
    assert not first.samefile(other)
    paths = [str(first), str(other)]
    preflight = _preflight(paths[:1], monkeypatch)
    reader = AdmittedResourceReader.from_resource_preflight(paths[:1], preflight)
    assert not reader.admits(other)
    with pytest.raises(PreconditionError):
        AdmittedResourceReader.from_resource_preflight(paths, preflight)
    with pytest.raises(PreconditionError), reader.guard(paths, purpose="labels"):
        pytest.fail("unreviewed sibling reached the parser")

    both = admitted_reader(paths, monkeypatch)
    with both.guard(paths, purpose="labels"):
        assert [
            parsed_delimited_table(path, delimiter="\t").dict_rows() for path in paths
        ] == [[{"label": "left"}], [{"label": "rest"}]]


def test_parser_guard_rechecks_alias_even_when_target_was_also_requested(
    admitted_table_and_replacement,
):
    reader, path, outside = admitted_table_and_replacement
    alias = path.with_name("alias.tsv")
    try:
        alias.symlink_to(path)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symbolic links are unavailable: {exc}")

    with (
        pytest.raises(PreconditionError) as raised,
        reader.guard([path, alias], purpose="events table"),
    ):
        alias.unlink()
        alias.symlink_to(outside)
    assert (
        raised.value.diagnostics["code"]
        == "interpretation_resource_changed_after_admission"
    )
    assert raised.value.diagnostics["parse_started"] is True


def test_reader_rejects_symlink_replacement_without_opening_its_target(
    admitted_table_and_replacement,
    monkeypatch,
) -> None:
    reader, path, outside = admitted_table_and_replacement
    path.unlink()
    try:
        path.symlink_to(outside)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symbolic links are unavailable: {exc}")

    opened_replacement: list[Path] = []
    original_open = Path.open

    def _observed_open(candidate: Path, *args, **kwargs):
        if candidate == path:
            opened_replacement.append(candidate)
        return original_open(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _observed_open)

    with pytest.raises(PreconditionError) as raised:
        reader.assert_unchanged(path, purpose="cached Data Interpretation preview")

    assert raised.value.diagnostics["code"] == (
        "interpretation_resource_changed_after_admission"
    )
    assert opened_replacement == []


def test_reader_rejects_open_race_before_reading_replacement_target(
    admitted_table_and_replacement,
    monkeypatch,
) -> None:
    reader, path, outside = admitted_table_and_replacement
    original_open = os.open

    def _raced_open(candidate, flags, *args, **kwargs):
        if Path(candidate) == path:
            return original_open(outside, flags, *args, **kwargs)
        return original_open(candidate, flags, *args, **kwargs)

    probe_reads: list[bool] = []

    def _observed_probe(handle, file_bytes):
        probe_reads.append(True)
        return "unreachable"

    monkeypatch.setattr(os, "open", _raced_open)
    monkeypatch.setattr(
        data_interpretation_resource_reader,
        "content_probe_sha256",
        _observed_probe,
    )

    with pytest.raises(PreconditionError) as raised:
        reader.assert_unchanged(path, purpose="cached Data Interpretation preview")

    assert raised.value.diagnostics["code"] == (
        "interpretation_resource_changed_after_admission"
    )
    assert probe_reads == []


def test_guard_expands_explicit_brainvision_parser_dependencies(
    tmp_path,
    monkeypatch,
) -> None:
    vhdr_path = tmp_path / "subject.vhdr"
    eeg_path = tmp_path / "subject.eeg"
    vmrk_path = tmp_path / "subject.vmrk"
    vhdr_path.write_bytes(b"header")
    eeg_path.write_bytes(b"signal")
    vmrk_path.write_bytes(b"marker")
    paths = [str(vhdr_path), str(eeg_path), str(vmrk_path)]
    reader = AdmittedResourceReader.from_resource_preflight(
        paths,
        _preflight(paths, monkeypatch),
        dependent_files={
            str(vhdr_path): [str(eeg_path), str(vmrk_path)],
        },
    )

    vmrk_path.write_bytes(b"Marker")

    with (
        pytest.raises(PreconditionError) as raised,
        reader.guard([vhdr_path], purpose="embedded EEG event preview"),
    ):
        pass

    assert_filesystem_paths_equal(raised.value.diagnostics["path"], vmrk_path)
    assert raised.value.diagnostics["purpose"] == "embedded EEG event preview"


def test_rebinding_parser_dependencies_rejects_a_new_unadmitted_reference(
    tmp_path,
    monkeypatch,
) -> None:
    vhdr_path = tmp_path / "subject.vhdr"
    admitted_eeg_path = tmp_path / "subject.eeg"
    changed_eeg_path = tmp_path / "changed.eeg"
    vhdr_path.write_bytes(b"header")
    admitted_eeg_path.write_bytes(b"admitted signal")
    changed_eeg_path.write_bytes(b"changed signal")
    admitted_paths = [str(vhdr_path), str(admitted_eeg_path)]
    reader = AdmittedResourceReader.from_resource_preflight(
        admitted_paths,
        _preflight(admitted_paths, monkeypatch),
        dependent_files={str(vhdr_path): [str(admitted_eeg_path)]},
    )

    with pytest.raises(PreconditionError) as raised:
        reader.with_dependent_files(
            {str(vhdr_path): [str(changed_eeg_path)]},
        )

    assert raised.value.diagnostics["code"] == "interpretation_resource_not_admitted"
    assert_filesystem_paths_equal(raised.value.diagnostics["owner_path"], vhdr_path)
    assert_filesystem_path_lists_equal(
        raised.value.diagnostics["missing_paths"],
        [changed_eeg_path],
    )
