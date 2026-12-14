from pathlib import Path
from threading import Event

import pytest

from tests.unit.backend.application.application_test_support import (
    THREAD_WATCHDOG_SECONDS,
    _paused_command,
)
from tests.unit.backend.application.discovery_commands import run_discovery
from XBrainLab.backend.application import (
    ApplicationService,
    ErrorType,
)
from XBrainLab.backend.application.commands import (
    ReviewInterpretationCommand,
    ScanSourceCommand,
)
from XBrainLab.backend.application.data_interpretation_service import (
    DataInterpretationCommandService,
)
from XBrainLab.backend.application.owned_work import (
    OwnedOperationSnapshot,
    OwnedWorkPhase,
)
from XBrainLab.backend.load_data.bids_subject_catalog import (
    inspect_bids_subject_catalog,
)
from XBrainLab.backend.load_data.scan import (
    discover_source_preflight_scope,
)
from XBrainLab.backend.study import Study


def _write_bids_dataset(root: Path) -> None:
    (root / "dataset_description.json").write_text(
        '{"Name": "subject-selection", "BIDSVersion": "1.9.0"}',
        encoding="utf-8",
    )
    (root / "participants.tsv").write_text(
        "participant_id\nsub-01\nsub-02\nsub-03\n",
        encoding="utf-8",
    )
    for subject, session, task, runs in (
        ("01", "01", "p300", ("1", "2")),
        ("02", "02", "mi", ("1",)),
        ("03", "01", "rest", ("1",)),
    ):
        eeg_dir = root / f"sub-{subject}" / f"ses-{session}" / "eeg"
        eeg_dir.mkdir(parents=True)
        for run in runs:
            stem = f"sub-{subject}_ses-{session}_task-{task}_run-{run}"
            (eeg_dir / f"{stem}_eeg.fif").write_bytes(b"header only")
            (eeg_dir / f"{stem}_events.tsv").write_text(
                "onset\tduration\ttrial_type\n0\t1\ttarget\n",
                encoding="utf-8",
            )


def _open_subject_catalog(root: Path) -> ApplicationService:
    service = ApplicationService(Study())
    catalog = service.execute(
        ScanSourceCommand(source_path=str(root), source_hint="bids", catalog_only=True)
    )
    assert catalog.ok
    return service


def _subject_review(root: Path, subject: str) -> ReviewInterpretationCommand:
    return ReviewInterpretationCommand(
        source_path=str(root),
        source_hint="bids",
        choices={"selected_bids_subjects": [subject]},
    )


def test_catalog_lists_subject_scope_without_materializing_tsv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_bids_dataset(tmp_path)
    original_read_text = Path.read_text

    def _guarded_read_text(path: Path, *args, **kwargs):
        if path.suffix.casefold() == ".tsv":
            pytest.fail(f"catalog materialized BIDS table: {path}")
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _guarded_read_text)

    catalog = inspect_bids_subject_catalog(tmp_path)

    assert catalog["subject_count"] == 3
    assert catalog["eeg_file_count"] == 4
    assert [item["subject"] for item in catalog["subjects"]] == ["01", "02", "03"]
    assert catalog["subjects"][0] == {
        "subject": "01",
        "label": "sub-01",
        "eeg_file_count": 2,
        "sessions": ["01"],
        "tasks": ["p300"],
        "runs": ["1", "2"],
    }


def test_selected_subject_scope_excludes_unselected_subject_payloads(
    tmp_path: Path,
) -> None:
    _write_bids_dataset(tmp_path)

    scope = discover_source_preflight_scope(
        source_path=str(tmp_path),
        source_hint="bids",
        selected_bids_subjects=["02"],
    )

    assert len(scope.eeg_files) == 1
    assert all("sub-02" in path for path in scope.eeg_files)
    assert all("sub-02" in path for path in scope.label_carriers)
    assert not any("sub-01" in path or "sub-03" in path for path in scope.paths)
    assert (
        str((tmp_path / "dataset_description.json").resolve()) in scope.metadata_files
    )
    assert str((tmp_path / "participants.tsv").resolve()) in scope.metadata_files


def test_selected_subject_scope_rejects_unknown_subject(tmp_path: Path) -> None:
    _write_bids_dataset(tmp_path)

    with pytest.raises(ValueError, match="sub-99"):
        discover_source_preflight_scope(
            source_path=str(tmp_path),
            source_hint="bids",
            selected_bids_subjects=["99"],
        )


def test_scan_command_can_publish_lightweight_bids_catalog(tmp_path: Path) -> None:
    _write_bids_dataset(tmp_path)
    service = DataInterpretationCommandService(
        object(),
        data_filepath=lambda data: str(data),
    )

    result = run_discovery(
        service,
        ScanSourceCommand(
            source_path=str(tmp_path),
            source_hint="bids",
            catalog_only=True,
        ),
    )

    assert isinstance(result, tuple)
    message, diagnostics = result
    assert message == "Found 3 BIDS subject(s)."
    assert diagnostics["payload_type"] == "bids_subject_catalog"
    assert diagnostics["bids_subject_catalog"]["eeg_file_count"] == 4


def test_review_command_materializes_only_selected_bids_subject(tmp_path: Path) -> None:
    _write_bids_dataset(tmp_path)
    service = DataInterpretationCommandService(
        object(),
        data_filepath=lambda data: str(data),
    )

    result = run_discovery(
        service,
        _subject_review(tmp_path, "02"),
    )

    assert isinstance(result, tuple)
    scan = result[1]["scan_result"]
    assert len(scan["eeg_files"]) == 1
    assert all("sub-02" in path for path in scan["eeg_files"])
    assert all("sub-02" in path for path in scan["label_carriers"])


def _review_at_checkpoint(
    service: ApplicationService,
    command: ReviewInterpretationCommand,
    operation: OwnedOperationSnapshot,
    *,
    started: Event,
    release: Event,
    name: str,
    cancel: bool = False,
):
    with _paused_command(
        service, command, operation, started=started, release=release, name=name
    ) as results:
        snapshot = service.get_owned_operation(operation.operation_id)
        if cancel:
            assert service.cancel_owned_operation(operation.operation_id) is True

    assert snapshot.phase is OwnedWorkPhase.RUNNING
    assert len(results) == 1
    result = results[0]
    if cancel:
        assert result.failed
        assert result.error_type is ErrorType.CANCELLED
        assert service.get_owned_operation(operation.operation_id).phase is (
            OwnedWorkPhase.CANCELLED
        )
    else:
        assert result.ok
    return snapshot, result


def test_cached_bids_review_publishes_cancellable_metadata_materialization_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_bids_dataset(tmp_path)
    service = _open_subject_catalog(tmp_path)
    before = service.get_view_publication()

    from XBrainLab.backend.load_data import scan as data_interpretation_scan

    original_bids_summary = data_interpretation_scan._bids_summary
    materialization_started = Event()
    release_materialization = Event()

    def _blocking_bids_summary(*args, **kwargs):
        if kwargs.get("materialize") is not True:
            return original_bids_summary(*args, **kwargs)
        materialization_started.set()
        assert release_materialization.wait(timeout=THREAD_WATCHDOG_SECONDS)
        return original_bids_summary(*args, **kwargs)

    monkeypatch.setattr(
        data_interpretation_scan,
        "_bids_summary",
        _blocking_bids_summary,
    )
    command = _subject_review(tmp_path, "02")
    operation = service.begin_owned_operation(command)
    snapshot, cancelled = _review_at_checkpoint(
        service,
        command,
        operation,
        started=materialization_started,
        release=release_materialization,
        name="cached-bids-review-cancel",
        cancel=True,
    )

    assert snapshot.stage == "Materializing BIDS review metadata"
    assert snapshot.completed == 0
    assert snapshot.total == 8
    assert cancelled.diagnostics["state_preserved"] is True
    assert cancelled.changed_state.interpretation_changed is False
    assert service.get_view_publication() == before


def test_bids_review_advances_progress_before_slow_channel_metadata_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_bids_dataset(tmp_path)
    channels_path = (
        tmp_path
        / "sub-02"
        / "ses-02"
        / "eeg"
        / "sub-02_ses-02_task-mi_run-1_channels.tsv"
    )
    channels_path.write_text("name\tstatus\nCz\tgood\n", encoding="utf-8")
    service = _open_subject_catalog(tmp_path)

    from XBrainLab.backend.load_data import metadata as data_interpretation_metadata

    original_read_tsv = data_interpretation_metadata._read_tsv_rows
    channel_read_started = Event()
    release_channel_read = Event()

    def _blocking_channel_read(path: Path):
        if path.name.endswith("_channels.tsv"):
            channel_read_started.set()
            assert release_channel_read.wait(timeout=THREAD_WATCHDOG_SECONDS)
        return original_read_tsv(path)

    monkeypatch.setattr(
        data_interpretation_metadata,
        "_read_tsv_rows",
        _blocking_channel_read,
    )
    command = _subject_review(tmp_path, "02")
    snapshot, _result = _review_at_checkpoint(
        service,
        command,
        service.begin_owned_operation(command),
        started=channel_read_started,
        release=release_channel_read,
        name="bids-review-progress",
    )

    assert snapshot.stage == "Materializing BIDS review metadata"
    assert snapshot.completed == 7
    assert snapshot.total == 10


def test_bids_review_checkpoints_before_slow_metadata_preparation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_bids_dataset(tmp_path)
    service = _open_subject_catalog(tmp_path)

    from XBrainLab.backend.load_data import metadata as data_interpretation_metadata

    original_canonical_paths = data_interpretation_metadata._canonical_path_keys
    preparation_started = Event()
    release_preparation = Event()
    block_first_call = True

    def _blocking_canonical_paths(values):
        nonlocal block_first_call
        if (
            block_first_call
            and service.get_owned_operation(operation.operation_id).stage
            == "Materializing BIDS review metadata"
        ):
            block_first_call = False
            preparation_started.set()
            assert release_preparation.wait(timeout=THREAD_WATCHDOG_SECONDS)
        return original_canonical_paths(values)

    monkeypatch.setattr(
        data_interpretation_metadata,
        "_canonical_path_keys",
        _blocking_canonical_paths,
    )
    command = _subject_review(tmp_path, "02")
    operation = service.begin_owned_operation(command)
    snapshot, _cancelled = _review_at_checkpoint(
        service,
        command,
        operation,
        started=preparation_started,
        release=release_preparation,
        name="bids-review-metadata-preparation-progress",
        cancel=True,
    )

    assert snapshot.stage == "Materializing BIDS review metadata"
    assert snapshot.completed == 1
    assert snapshot.total == 8
    assert (
        snapshot.updated_at_monotonic - snapshot.started_at_monotonic
        < THREAD_WATCHDOG_SECONDS
    )


def test_cached_selected_bids_review_metadata_progress_is_monotonic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_bids_dataset(tmp_path)
    service = _open_subject_catalog(tmp_path)

    from XBrainLab.backend.load_data import scan as data_interpretation_scan

    original_checkpoint = data_interpretation_scan.owned_work_checkpoint
    observed: list[tuple[int | None, int | None]] = []

    def _capture_checkpoint(stage: str, **kwargs):
        if stage == data_interpretation_scan.BIDS_REVIEW_METADATA_STAGE:
            observed.append((kwargs.get("completed"), kwargs.get("total")))
        return original_checkpoint(stage, **kwargs)

    monkeypatch.setattr(
        data_interpretation_scan,
        "owned_work_checkpoint",
        _capture_checkpoint,
    )

    result = service.execute(_subject_review(tmp_path, "02"))

    assert result.ok
    assert observed == [(completed, 8) for completed in range(9)]


def test_bids_review_publishes_candidate_preparation_before_slow_label_review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_bids_dataset(tmp_path)
    service = _open_subject_catalog(tmp_path)

    from XBrainLab.backend.application import data_interpretation_service

    original_build_candidate = (
        data_interpretation_service.build_interpretation_candidate
    )
    candidate_started = Event()
    release_candidate = Event()

    def _blocking_build_candidate(*args, **kwargs):
        candidate_started.set()
        assert release_candidate.wait(timeout=THREAD_WATCHDOG_SECONDS)
        return original_build_candidate(*args, **kwargs)

    monkeypatch.setattr(
        data_interpretation_service,
        "build_interpretation_candidate",
        _blocking_build_candidate,
    )
    command = _subject_review(tmp_path, "02")
    snapshot, _result = _review_at_checkpoint(
        service,
        command,
        service.begin_owned_operation(command),
        started=candidate_started,
        release=release_candidate,
        name="bids-review-candidate-progress",
    )

    assert snapshot.stage == "Preparing interpretation candidate"
    assert snapshot.indeterminate is True
    assert snapshot.completed is None
    assert snapshot.total is None
