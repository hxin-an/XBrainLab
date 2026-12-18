"""Apply must load only the reviewed source bytes, paths and format dependencies."""

from __future__ import annotations

import os
from contextlib import ExitStack, contextmanager
from pathlib import Path

import numpy as np
import pytest

from tests.unit.backend.application.application_test_support import (
    _review_replacement,
    _use_test_raw_factory,
)
from tests.unit.backend.application.interpretation_test_support import (
    _pause_import_step,
    _paused_import,
    _service_with_previous_recording,
)
from tests.unit.backend.application.preprocess_test_support import (
    _minimal_raw,
    _write_reviewed_epoch_fixture,
)
from tests.unit.backend.load_data.interpretation_fixtures import (
    write_brainvision_fixture,
)
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    ErrorType,
    label_resource_admission,
)
from XBrainLab.backend.study import Study


def _replacement_command(service, eeg):
    return ApplyInterpretationCommand(
        candidate_id=_review_replacement(service, eeg), confirmed=True
    )


@pytest.mark.parametrize(
    "truncate_after",
    ["_resolve_apply_resource_preflight", "prepare_replacement_import"],
)
def test_apply_preserves_review_diagnostics_for_a_truncated_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, truncate_after: str
) -> None:
    eeg = tmp_path / "subject01_run1_raw.fif"
    _write_reviewed_epoch_fixture(eeg)
    service = ApplicationService()
    candidate_id = _review_replacement(service, eeg)
    owner = (
        service.dataset
        if truncate_after == "prepare_replacement_import"
        else service.interpretation
    )
    prepare = getattr(owner, truncate_after)

    def prepare_then_truncate(*args, **kwargs):
        prepared = prepare(*args, **kwargs)
        eeg.write_bytes(b"short")
        return prepared

    monkeypatch.setattr(owner, truncate_after, prepare_then_truncate)
    rejected = service.execute(
        ApplyInterpretationCommand(candidate_id=candidate_id, confirmed=True)
    )
    assert rejected.failed
    assert rejected.diagnostics["reason"] == "reviewed_content_size_changed"
    assert rejected.diagnostics["next_action"] == "preview_and_review_again"
    assert not rejected.state.interpretation.has_applied_interpretation


def test_missing_parent_during_apply_preserves_review_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "reviewed"
    folder.mkdir()
    eeg = folder / "subject01_run1_raw.fif"
    _write_reviewed_epoch_fixture(eeg, channel_names=("C3",))
    service = ApplicationService(Study())
    command = _replacement_command(service, eeg)
    admit = label_resource_admission.admit_reviewed_labels

    def move_after_admission(*args):
        result = admit(*args)
        folder.rename(tmp_path / "moved")
        return result

    monkeypatch.setattr(
        label_resource_admission,
        "admit_reviewed_labels",
        move_after_admission,
    )
    result = service.execute(command)
    assert result.failed and result.recoverable
    assert result.diagnostics["next_action"] == "preview_and_review_again"
    assert not result.state.interpretation.has_applied_interpretation


def test_apply_cannot_commit_without_final_content_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eeg = tmp_path / "subject01_run1_raw.fif"
    _write_reviewed_epoch_fixture(eeg)
    service = ApplicationService()
    command = _replacement_command(service, eeg)
    with monkeypatch.context() as patcher:
        patcher.setattr(
            service.interpretation, "verify_prepared_apply_content", lambda data: data
        )
        rejected = service.execute(command)
    assert rejected.failed
    assert rejected.error_type is ErrorType.PRECONDITION
    assert not rejected.state.interpretation.has_applied_interpretation
    assert service.execute(command).ok


def _set_reproducible_mtime(path: Path) -> None:
    # WSL mounts of Windows drives may round utime to whole seconds.
    timestamp = int(path.stat().st_mtime)
    os.utime(path, (timestamp, timestamp))


@pytest.mark.platform_contract
@pytest.mark.skipif(os.name != "nt", reason="Win32 directory sharing contract")
@pytest.mark.parametrize(
    ("entry", "source"),
    [
        ("prepare_replacement_import", "fif"),
        ("_read_recording", "fif"),
        ("_read_recording", "brainvision_marker"),
    ],
)
def test_apply_keeps_source_parent_in_place_only_while_loading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str, source: str
) -> None:
    folder = tmp_path / "active"
    folder.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    if source == "brainvision_marker":
        eeg, _, marker = write_brainvision_fixture(tmp_path)
        header = eeg.read_text(encoding="utf-8")
        eeg.write_text(
            header.replace(marker.name, f"active/{marker.name}"), encoding="utf-8"
        )
        marker = marker.rename(folder / marker.name)
        contents = marker.read_bytes() + b"Mk1=Comment,0.0,101,1,0\n"
        marker.write_bytes(contents)
        (other / marker.name).write_bytes(contents.replace(b"0.0,", b"7.0,"))
    else:
        eeg = folder / "subject01_run1_raw.fif"
        _write_reviewed_epoch_fixture(eeg, channel_names=("C3",))
        _write_reviewed_epoch_fixture(other / eeg.name, channel_names=("C4",))
    held = tmp_path / "held"
    study = Study()
    service = ApplicationService(study)
    command = _replacement_command(service, eeg)
    read = getattr(service.dataset, entry)

    def attempt_swap(path):
        (folder / "unrelated.txt").touch()
        try:
            folder.rename(held)
        except PermissionError:
            return read(path)
        other.rename(folder)
        try:
            return read(path)
        finally:
            folder.rename(other)
            held.rename(folder)

    monkeypatch.setattr(service.dataset, entry, attempt_swap)
    result = service.execute(command)
    assert result.ok
    assert (folder / "unrelated.txt").exists()
    recording = study.data_manager.loaded_data_list[0].get_mne()
    if source == "brainvision_marker":
        assert recording.annotations is not None
        assert list(recording.annotations.description) == ["Comment/0.0"]
    else:
        assert recording.ch_names == ["C3"]
    folder.rename(held)
    held.rename(folder)


def test_apply_rejects_fif_restored_after_loading_different_channels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    eeg = tmp_path / "subject01_run1_raw.fif"
    _write_reviewed_epoch_fixture(eeg, channel_names=("C4",))
    unreviewed = eeg.read_bytes()
    _write_reviewed_epoch_fixture(eeg, channel_names=("C3",))
    reviewed = eeg.read_bytes()
    assert len(unreviewed) == len(reviewed)
    _set_reproducible_mtime(eeg)
    service, previous = _service_with_previous_recording(tmp_path)
    study = service.study
    command = _replacement_command(service, eeg)
    read = service.dataset._read_recording
    loaded_channels = []

    def read_then_restore(path):
        original = eeg.stat()
        eeg.write_bytes(unreviewed)
        try:
            raw = read(path)
            loaded_channels.extend(raw.get_mne().ch_names)
            return raw
        finally:
            eeg.write_bytes(reviewed)
            os.utime(eeg, ns=(original.st_atime_ns, original.st_mtime_ns))

    with monkeypatch.context() as patcher:
        patcher.setattr(service.dataset, "_read_recording", read_then_restore)
        rejected = service.execute(command)

    assert loaded_channels == ["C4"]
    assert eeg.read_bytes() == reviewed
    assert rejected.failed
    assert rejected.diagnostics["code"] == "interpretation_apply_resource_changed"
    assert study.data_manager.loaded_data_list == [previous]
    assert service.execute(command).ok
    assert study.data_manager.loaded_data_list[0].get_mne().ch_names == ["C3"]


@pytest.mark.parametrize("change", ["replace", "rewrite", "remove"])
def test_apply_rejects_source_changed_after_its_final_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    from XBrainLab.backend.load_data import content_identity

    eeg = tmp_path / "subject01_run1_raw.fif"
    _write_reviewed_epoch_fixture(eeg)
    reviewed = eeg.read_bytes()
    _set_reproducible_mtime(eeg)
    previous = _minimal_raw(tmp_path / "previous.fif")
    study = Study()
    study.set_loaded_data_list([previous], force_update=True)
    service = ApplicationService(study)
    _use_test_raw_factory(service)
    command = _replacement_command(service, eeg)
    original_hash = content_identity._stable_stream_sha256
    hashed = []

    def hash_then_change(path):
        result = original_hash(path)
        if path == eeg:
            hashed.append(path)
            if change == "remove":
                eeg.unlink()
            else:
                original = eeg.stat()
                replacement = eeg if change == "rewrite" else eeg.with_suffix(".tmp")
                replacement.write_bytes(reviewed[:-1] + bytes([reviewed[-1] ^ 1]))
                os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
                if change == "replace":
                    replacement.replace(eeg)
                else:
                    assert eeg.stat().st_ino == original.st_ino
                assert eeg.stat().st_size == original.st_size
                assert eeg.stat().st_mtime_ns == original.st_mtime_ns
        return result

    with monkeypatch.context() as patcher:
        patcher.setattr(content_identity, "_stable_stream_sha256", hash_then_change)
        rejected = service.execute(command)

    assert hashed == [eeg]
    assert rejected.failed
    assert rejected.error_type is ErrorType.PRECONDITION
    assert rejected.diagnostics["state_preserved"] is True
    assert not rejected.state.interpretation.has_applied_interpretation
    assert study.data_manager.loaded_data_list == [previous]

    eeg.write_bytes(reviewed)
    assert service.execute(command).ok
    assert study.data_manager.loaded_data_list[0].get_filepath() == str(eeg)


def test_apply_interpretation_rehashes_content_before_short_commit_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from XBrainLab.backend.application.data_interpretation_apply_preparation import (
        SourceFileBoundary,
        capture_source_file_boundaries,
    )

    eeg_path = tmp_path / "subject01_run1_raw.fif"
    _write_reviewed_epoch_fixture(eeg_path)
    reviewed_bytes = eeg_path.read_bytes()
    rewritten_bytes = reviewed_bytes[:-1] + bytes([reviewed_bytes[-1] ^ 1])
    _set_reproducible_mtime(eeg_path)
    service, old_raw = _service_with_previous_recording(tmp_path)
    study = service.study
    candidate_id = _review_replacement(service, eeg_path)
    candidate = service.interpretation.state.resolve_candidate(candidate_id)
    initial_stat = eeg_path.stat()
    # Replay one stale file identity so only the final digest can catch the edit.
    with ExitStack() as parents:
        (untrusted_stat_boundary,), _ = capture_source_file_boundaries(
            candidate.content_identity, parents
        )
    with monkeypatch.context() as patcher:
        patcher.setattr(
            SourceFileBoundary,
            "capture",
            classmethod(lambda _cls, _path, **_kwargs: untrusted_stat_boundary),
        )

        preparation_ready, release_preparation = _pause_import_step(
            patcher, "verify_prepared_apply_content", owner=service.interpretation
        )
        command = ApplyInterpretationCommand(
            candidate_id=candidate_id,
            confirmed=True,
        )
        with _paused_import(
            service, command, preparation_ready, release_preparation
        ) as (
            _operation,
            results,
        ):
            eeg_path.write_bytes(rewritten_bytes)
            os.utime(
                eeg_path,
                ns=(initial_stat.st_atime_ns, initial_stat.st_mtime_ns),
            )
            assert eeg_path.stat().st_size == initial_stat.st_size
            assert eeg_path.stat().st_mtime_ns == initial_stat.st_mtime_ns

    rejected = results[0]
    assert rejected.failed
    assert rejected.error_type is ErrorType.PRECONDITION
    assert rejected.diagnostics["reason"] == "reviewed_content_or_contract_changed"
    assert study.data_manager.loaded_data_list == [old_raw]
    assert rejected.state.interpretation.has_applied_interpretation is False

    eeg_path.write_bytes(reviewed_bytes)
    retry = service.execute(
        command,
        operation_id=service.begin_owned_operation(command).operation_id,
    )

    assert retry.ok
    assert retry.state.interpretation.has_applied_interpretation is True
    assert study.data_manager.loaded_data_list[0].get_filepath() == str(eeg_path)


@pytest.mark.platform_contract
@pytest.mark.parametrize("during", ["verification", "hash"])
def test_apply_never_verifies_a_different_fif_than_it_loaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during: str
) -> None:
    from XBrainLab.backend.load_data import content_identity

    root = tmp_path.resolve()
    active, other, reviewed = root / "active", root / "other", root / "reviewed"
    active.mkdir()
    other.mkdir()
    eeg = active / "subject01_run1_raw.fif"
    _write_reviewed_epoch_fixture(eeg, channel_names=("C3",))
    _write_reviewed_epoch_fixture(other / eeg.name, channel_names=("C4",))
    assert eeg.stat().st_size == (other / eeg.name).stat().st_size
    study = Study()
    previous = _minimal_raw(root / "previous.fif")
    study.set_loaded_data_list([previous], force_update=True)
    service = ApplicationService(study)
    command = _replacement_command(service, eeg)
    admit = label_resource_admission.admit_reviewed_labels

    def swap_before_load(*args):
        resources = admit(*args)
        active.rename(reviewed)
        other.rename(active)
        return resources

    owner: object
    if during == "hash":
        owner, name = content_identity, "_stable_stream_sha256"
    else:
        owner, name = service.interpretation, "verify_prepared_apply_content"
    verify = getattr(owner, name)
    attempts: list[str] = []

    def verify_original(value):
        attempts.append(during)
        try:
            active.rename(other)
        except PermissionError:
            return verify(value)
        reviewed.rename(active)
        try:
            return verify(value)
        finally:
            active.rename(reviewed)
            other.rename(active)

    monkeypatch.setattr(
        label_resource_admission, "admit_reviewed_labels", swap_before_load
    )
    monkeypatch.setattr(owner, name, verify_original)
    rejected = service.execute(command)
    assert attempts == [during]
    assert rejected.failed and rejected.error_type is ErrorType.PRECONDITION
    assert study.data_manager.loaded_data_list == [previous]
    assert not rejected.state.interpretation.has_applied_interpretation
    active.rename(other)
    reviewed.rename(active)


@contextmanager
def _redirect_during_read(link: Path, target: Path):
    # Windows pins the entry. POSIX permits the change but must reject publication.
    parked = link.with_name("parked")
    if os.name == "nt":
        with pytest.raises(PermissionError):
            link.rename(parked)
        yield
        return
    link.rename(parked)
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
        yield
    finally:
        link.unlink(missing_ok=True)
        parked.rename(link)


@pytest.mark.platform_contract
@pytest.mark.parametrize(
    "alias", ["directory", "chain", "marker", "case", "stable", "revisit"]
)
def test_brainvision_apply_uses_only_reviewed_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, alias: str
) -> None:
    root = tmp_path.resolve()
    header, _, marker = write_brainvision_fixture(root)
    active = root / "active"
    reviewed = root / ("Active" if alias == "case" else "reviewed")
    other = root / "other"
    reviewed.mkdir()
    other.mkdir()
    header.write_text(
        header.read_text(encoding="utf-8").replace(
            marker.name, f"active/{marker.name}"
        ),
        encoding="utf-8",
    )
    marker = marker.rename(reviewed / marker.name)
    contents = marker.read_bytes() + b"Mk1=Comment,0.0,101,1,0\n"
    marker.write_bytes(contents)
    (other / marker.name).write_bytes(contents.replace(b"0.0,", b"7.0,"))
    if alias == "case" and active.exists():
        pytest.skip("Case-insensitive filesystem")
    if os.name == "nt" and alias != "case":
        probe = root / "link_probe"
        try:
            probe.symlink_to(marker)
        except OSError as exc:
            if exc.winerror == 1314:
                pytest.skip("Windows symlink privilege unavailable")
            raise
        probe.unlink()
    link, target = active, other
    if alias == "marker":
        active.mkdir()
        link, target = active / marker.name, other / marker.name
        link.symlink_to(marker)
    elif alias in {"chain", "stable"}:
        link = root / "current"
        link.symlink_to(reviewed, target_is_directory=True)
        active.symlink_to(link.name, target_is_directory=True)
    elif alias != "case":
        active.symlink_to(reviewed, target_is_directory=True)
        if alias == "revisit":
            marker.rename(reviewed / "markers.vmrk")
            marker.symlink_to(Path("..") / "active" / "markers.vmrk")

    study = Study()
    service = ApplicationService(study)
    command = _replacement_command(service, header)
    read = service.dataset._read_recording

    def load(path):
        if alias in {"stable", "revisit"}:
            return read(path)
        if alias == "case":
            other.rename(active)
            try:
                return read(path)
            finally:
                active.rename(other)
        with _redirect_during_read(link, target):
            return read(path)

    monkeypatch.setattr(service.dataset, "_read_recording", load)
    result = service.execute(command)
    if alias in {"stable", "revisit"} or (os.name == "nt" and alias != "case"):
        assert result.ok
        recording = study.data_manager.loaded_data_list[0].get_mne()
        assert recording.annotations is not None
        assert list(recording.annotations.description) == ["Comment/0.0"]
    else:
        assert result.failed
        assert result.diagnostics["code"] == (
            "interpretation_apply_resource_unavailable"
            if alias == "case"
            else "interpretation_apply_resource_changed"
        )
        assert not result.state.interpretation.has_applied_interpretation
        assert not study.data_manager.loaded_data_list


@pytest.mark.platform_contract
@pytest.mark.parametrize(
    "mode", ["stable", "swap", "fallback", "junction", "leading_space", "datfile_first"]
)
def test_eeglab_apply_uses_reviewed_external_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from scipy.io import savemat

    header = tmp_path / "subject.set"
    reviewed = tmp_path / "reviewed"
    reviewed.mkdir()
    active = tmp_path / "active"
    samples = np.ones(200, dtype="<f4")
    samples.tofile(reviewed / "signal.fdt")
    (samples * 7).tofile(header.with_suffix(".fdt"))
    reference = "active/signal.fdt"
    if mode == "leading_space":
        reference = " reviewed/signal.fdt"
    elif mode == "datfile_first":
        reference = "reviewed/signal.fdt"
    elif mode == "junction":
        if os.name != "nt":
            pytest.skip("Windows directory junction")
        import importlib

        importlib.import_module("_winapi").CreateJunction(str(reviewed), str(active))
    elif mode == "fallback":
        reference = "Reviewed/signal.fdt"
        if (tmp_path / "Reviewed").exists():
            pytest.skip("Requires a case-sensitive filesystem")
    else:
        try:
            active.symlink_to(reviewed, target_is_directory=True)
        except OSError as exc:
            if os.name == "nt" and exc.winerror == 1314:
                pytest.skip("Windows symlink privilege unavailable")
            raise
    savemat(
        header,
        {
            "EEG": {
                "nbchan": 1,
                "pnts": 100,
                "trials": 2,
                **({"datfile": "subject.fdt"} if mode == "datfile_first" else {}),
                "data": reference,
                "srate": 100,
                "xmin": 0.0,
                "xmax": 0.99,
                "chanlocs": [],
                "epoch": [{"eventtype": "A"}, {"eventtype": "B"}],
                "event": [{"type": "A", "latency": 1}, {"type": "B", "latency": 101}],
            }
        },
    )
    if mode == "datfile_first":
        from XBrainLab.backend.load_data.eeglab_set_preflight import (
            eeglab_external_data_dependency,
        )

        assert eeglab_external_data_dependency(header) == str(
            (reviewed / "signal.fdt").resolve()
        )

    study = Study()
    service = ApplicationService(study)
    command = _replacement_command(service, header)
    if mode in {"swap", "junction"}:
        other = tmp_path / "other"
        other.mkdir()
        (samples * 7).tofile(other / "signal.fdt")
        read = service.dataset._read_recording

        def load(path):
            with _redirect_during_read(active, other):
                return read(path)

        monkeypatch.setattr(service.dataset, "_read_recording", load)
    result = service.execute(command)
    if result.ok:
        epochs = study.data_manager.loaded_data_list[0].get_mne()
        np.testing.assert_allclose(epochs.get_data(), 1e-6)
    if mode in {"stable", "datfile_first"} or (
        os.name == "nt" and mode in {"swap", "junction"}
    ):
        assert result.ok, result.diagnostics
    else:
        assert result.failed
        assert result.diagnostics["code"] == (
            "interpretation_apply_resource_unavailable"
            if mode in {"fallback", "leading_space"}
            else "interpretation_apply_resource_changed"
        )
        assert not study.data_manager.loaded_data_list
