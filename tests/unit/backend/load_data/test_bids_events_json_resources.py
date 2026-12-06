from __future__ import annotations

import json
import os
import shutil
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import mne
import numpy as np
import pytest

from XBrainLab.backend.application import (
    ApplicationService,
    PreviewInterpretationCommand,
    ReviewInterpretationCommand,
    ScanSourceCommand,
)
from XBrainLab.backend.application import data_interpretation_service as service_module
from XBrainLab.backend.application.errors import PreconditionError
from XBrainLab.backend.application.resource_guard import (
    ResourceChecker,
    ResourcePreflightResult,
)
from XBrainLab.backend.load_data import bids as data_interpretation_bids
from XBrainLab.backend.load_data import bids_resources, import_resource_estimation
from XBrainLab.backend.load_data import (
    content_identity as data_interpretation_content_identity,
)
from XBrainLab.backend.load_data import (
    resource_reader as data_interpretation_resource_reader,
)


def _write_bids_run(
    root: Path, *, run: int = 1, session: str | None = None
) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    (root / "dataset_description.json").write_text(
        json.dumps({"Name": "events-sidecar-test", "BIDSVersion": "1.11.1"}),
        encoding="utf-8",
    )
    subject_dir = root / "sub-01"
    eeg_dir = (subject_dir / f"ses-{session}" if session else subject_dir) / "eeg"
    eeg_dir.mkdir(parents=True, exist_ok=True)
    session_entity = f"_ses-{session}" if session else ""
    stem = f"sub-01{session_entity}_task-mi_run-{run}"
    eeg_path = eeg_dir / f"{stem}_eeg.fif"
    events_path = eeg_dir / f"{stem}_events.tsv"
    info = mne.create_info(["Cz"], sfreq=100.0, ch_types="eeg")
    raw = mne.io.RawArray(np.zeros((1, 200)), info, verbose="ERROR")
    raw.save(eeg_path, overwrite=True, verbose="ERROR")
    events_path.write_text(
        "onset\tduration\ttrial_type\tvalue\n0\t1\tleft\t1\n",
        encoding="utf-8",
    )
    return eeg_path.resolve(), events_path.resolve()


def _safe_preflight(paths: list[str]) -> ResourcePreflightResult:
    return ResourcePreflightResult(
        (),
        {
            "risk_level": "safe",
            "files": [
                {
                    "path": path,
                    "file_bytes": Path(path).stat().st_size,
                    "resource_kind": "scan_metadata",
                }
                for path in paths
            ],
        },
    )


def test_events_json_candidates_stop_at_dataset_root_and_keep_inheritance(
    tmp_path: Path,
) -> None:
    root = tmp_path / "container" / "bids"
    _eeg_path, events_path = _write_bids_run(root)
    local_sidecar = events_path.with_suffix(".json")
    subject_sidecar = root / "sub-01" / "task-mi_events.json"
    root_sidecar = root / "events.json"
    outside_task_sidecar = root.parent / "task-mi_events.json"
    outside_default_sidecar = root.parent / "events.json"
    for sidecar in (
        local_sidecar,
        subject_sidecar,
        root_sidecar,
        outside_task_sidecar,
        outside_default_sidecar,
    ):
        sidecar.write_text("{}", encoding="utf-8")

    candidates = set(bids_resources.bids_events_json_candidates(events_path))

    assert {local_sidecar, subject_sidecar, root_sidecar} <= candidates
    assert outside_task_sidecar not in candidates
    assert outside_default_sidecar not in candidates


@pytest.mark.parametrize("outside_name", ["task-mi_events.json", "events.json"])
def test_review_does_not_admit_or_read_events_json_outside_dataset_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outside_name: str,
) -> None:
    root = tmp_path / "container" / "bids"
    _eeg_path, events_path = _write_bids_run(root)
    legal_sidecars = {
        events_path.with_suffix(".json"),
        root / "sub-01" / "task-mi_events.json",
        root / "events.json",
    }
    for sidecar in legal_sidecars:
        sidecar.write_text(
            json.dumps({"trial_type": {"Description": str(sidecar.parent)}}),
            encoding="utf-8",
        )
    outside_sidecar = root.parent / outside_name
    outside_sidecar.write_text(
        json.dumps({"trial_type": {"Levels": {"left": "OUTSIDE DATASET"}}}),
        encoding="utf-8",
    )
    observed_sidecars = {*legal_sidecars, outside_sidecar}
    checked_scopes: list[list[str]] = []
    real_preflight = service_module.check_import_resource_preflight

    def _capture_preflight(paths: list[str]) -> ResourcePreflightResult:
        scope = list(paths)
        checked_scopes.append(scope)
        return real_preflight(scope)

    opened: Counter[Path] = Counter()
    real_path_open = Path.open

    def _observed_open(path: Path, *args, **kwargs):
        resolved = path.resolve()
        if resolved in observed_sidecars:
            opened[resolved] += 1
        return real_path_open(path, *args, **kwargs)

    monkeypatch.setattr(
        service_module,
        "check_import_resource_preflight",
        _capture_preflight,
    )
    monkeypatch.setattr(
        ResourceChecker,
        "get_system_ram_status",
        staticmethod(
            lambda: {
                "available_bytes": 10**12,
                "total_bytes": 10**12,
                "used_bytes": 0,
            }
        ),
    )
    monkeypatch.setattr(Path, "open", _observed_open)

    result = ApplicationService().execute(
        ReviewInterpretationCommand(
            source_path=str(root),
            source_hint="bids",
        ),
    )

    assert result.failed is False
    assert checked_scopes
    admitted = {Path(path).resolve() for path in checked_scopes[0]}
    assert legal_sidecars <= admitted
    assert outside_sidecar not in admitted
    assert opened == Counter({path.resolve(): 2 for path in legal_sidecars})
    assert (
        "OUTSIDE DATASET" not in result.diagnostics["candidate"]["class_map"].values()
    )


def test_events_carrier_symlink_outside_bids_root_is_rejected_without_loading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "bids"
    root.mkdir()
    (root / "dataset_description.json").write_text("{}", encoding="utf-8")
    carrier = root / "sub-01" / "eeg" / "sub-01_task-mi_events.tsv"
    carrier.parent.mkdir(parents=True)
    outside_carrier = tmp_path / "outside_events.tsv"
    outside_carrier.write_text(
        "onset\tduration\ttrial_type\n0\t1\tOUTSIDE\n",
        encoding="utf-8",
    )
    try:
        carrier.symlink_to(outside_carrier)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symbolic links are unavailable: {exc}")
    opened: list[Path] = []
    real_path_open = Path.open

    def _observe_outside_open(path: Path, *args, **kwargs):
        if path.resolve(strict=False) == outside_carrier.resolve():
            opened.append(path)
        return real_path_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _observe_outside_open)

    with pytest.raises(PreconditionError) as raised:
        bids_resources.bids_events_json_resource_paths([str(carrier)])

    diagnostics = raised.value.diagnostics["bids_events_json"]
    assert diagnostics["code"] == "bids_resource_outside_dataset_root"
    assert diagnostics["resource_kind"] == "events_carrier"
    assert diagnostics["content_loading_started"] is False
    assert opened == []


def test_events_json_symlink_outside_bids_root_is_rejected_without_loading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "bids"
    _eeg_path, events_path = _write_bids_run(root)
    sidecar = events_path.with_suffix(".json")
    outside_sidecar = tmp_path / "outside_events.json"
    outside_sidecar.write_text(
        json.dumps({"trial_type": {"Levels": {"left": "OUTSIDE"}}}),
        encoding="utf-8",
    )
    try:
        sidecar.symlink_to(outside_sidecar)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symbolic links are unavailable: {exc}")
    opened: list[Path] = []
    real_path_open = Path.open

    def _observe_outside_open(path: Path, *args, **kwargs):
        if path.resolve(strict=False) == outside_sidecar.resolve():
            opened.append(path)
        return real_path_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _observe_outside_open)

    with pytest.raises(PreconditionError) as raised:
        paths = bids_resources.bids_events_json_resource_paths([str(events_path)])
        bids_resources.BidsEventsJsonReader.from_paths(paths)

    diagnostics = raised.value.diagnostics["bids_events_json"]
    assert diagnostics["code"] == "bids_resource_outside_dataset_root"
    assert diagnostics["resource_kind"] == "events_json_sidecar"
    assert diagnostics["content_loading_started"] is False
    assert opened == []


def test_events_json_reparse_like_alias_outside_root_is_rejected_without_loading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "bids"
    _eeg_path, events_path = _write_bids_run(root)
    sidecar = events_path.with_suffix(".json")
    sidecar.write_text("{}", encoding="utf-8")
    outside_sidecar = tmp_path / "outside_events.json"
    outside_sidecar.write_text('{"outside": true}', encoding="utf-8")
    real_resolve = Path.resolve

    def _resolve_reparse_alias(path: Path, strict: bool = False) -> Path:
        if path == sidecar:
            return real_resolve(outside_sidecar, strict=strict)
        return real_resolve(path, strict=strict)

    opened: list[Path] = []
    real_path_open = Path.open

    def _observe_outside_open(path: Path, *args, **kwargs):
        if real_resolve(path, strict=False) == real_resolve(outside_sidecar):
            opened.append(path)
        return real_path_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", _resolve_reparse_alias)
    monkeypatch.setattr(Path, "open", _observe_outside_open)

    with pytest.raises(PreconditionError) as raised:
        paths = bids_resources.bids_events_json_resource_paths([str(events_path)])
        bids_resources.BidsEventsJsonReader.from_paths(paths)

    diagnostics = raised.value.diagnostics["bids_events_json"]
    assert diagnostics["code"] == "bids_resource_outside_dataset_root"
    assert diagnostics["resource_kind"] == "events_json_sidecar"
    assert diagnostics["content_loading_started"] is False
    assert opened == []


def test_events_json_candidates_find_dataset_root_beyond_eight_ancestors(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bids"
    root.mkdir()
    (root / "dataset_description.json").write_text("{}", encoding="utf-8")
    deep_directory = root.joinpath(*(f"level-{index}" for index in range(10)))
    deep_directory.mkdir(parents=True)
    events_path = deep_directory / "sub-01_task-mi_events.tsv"
    events_path.write_text("onset\tduration\n0\t1\n", encoding="utf-8")
    for name in ("task-mi_events.json", "events.json"):
        (root / name).write_text("{}", encoding="utf-8")

    candidates = bids_resources.bids_events_json_candidates(events_path)

    assert root / "task-mi_events.json" in candidates
    assert root / "events.json" in candidates


def test_non_bids_events_carrier_limits_sidecars_to_local_directory(
    tmp_path: Path,
) -> None:
    carrier_directory = tmp_path / "loose"
    carrier_directory.mkdir()
    events_path = carrier_directory / "sub-01_task-mi_events.tsv"
    local_sidecar = events_path.with_suffix(".json")
    inherited_sidecar = tmp_path / "task-mi_events.json"
    local_sidecar.write_text("{}", encoding="utf-8")
    inherited_sidecar.write_text("{}", encoding="utf-8")

    candidates = bids_resources.bids_events_json_candidates(events_path)
    resource_paths = {
        Path(path)
        for path in bids_resources.bids_events_json_resource_paths([str(events_path)])
    }

    assert local_sidecar in candidates
    assert all(candidate.parent == carrier_directory for candidate in candidates)
    assert resource_paths == {local_sidecar.resolve()}


@pytest.mark.parametrize("failure", ["entry_limit", "unreadable", "replaced_ancestor"])
def test_fallback_json_discovery_cannot_return_an_incomplete_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from XBrainLab.backend.load_data import scan as scan_module

    root = tmp_path / "bids"
    carrier = root / "sub-01" / "eeg" / "sub-01_task-mi_events.tsv"
    carrier.parent.mkdir(parents=True)
    carrier.write_text("onset\tduration\n0\t1\n", encoding="utf-8")
    (root / "dataset_description.json").write_text("{}", encoding="utf-8")
    (root / "task-mi_events.json").write_text("{}", encoding="utf-8")
    budget = scan_module._ScanBudget(max_entries=1 if failure == "entry_limit" else 100)
    monkeypatch.setattr(scan_module, "_ScanBudget", lambda: budget)
    if failure == "unreadable":
        original_iterdir = Path.iterdir

        def denied_root(path):
            if path == root:
                raise PermissionError("Injected unreadable metadata ancestor")
            return original_iterdir(path)

        monkeypatch.setattr(Path, "iterdir", denied_root)
    elif failure == "replaced_ancestor":
        original_entries = budget.directory_entries

        def replace_after_listing(path):
            entries = original_entries(path)
            if path == root:
                moved = tmp_path / "original-bids"
                root.rename(moved)
                shutil.copytree(moved, root)
            return entries

        monkeypatch.setattr(budget, "directory_entries", replace_after_listing)

    with pytest.raises(PreconditionError) as raised:
        bids_resources.bids_events_json_candidates(carrier)

    assert budget.warnings
    diagnostics = raised.value.diagnostics["bids_events_json"]
    assert diagnostics["code"] == "events_json_discovery_incomplete"
    assert diagnostics["json_parsing_started"] is False


def test_review_admits_parses_and_rechecks_each_materializable_events_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "bids"
    _eeg_path, events_path = _write_bids_run(root)
    local_sidecar = events_path.with_suffix(".json")
    inherited_sidecar = root / "task-mi_events.json"
    local_sidecar.write_text(
        json.dumps({"trial_type": {"Description": "Movement class"}}),
        encoding="utf-8",
    )
    inherited_sidecar.write_text(
        json.dumps({"trial_type": {"Levels": {"left": "Left hand"}}}),
        encoding="utf-8",
    )
    sidecars = {local_sidecar.resolve(), inherited_sidecar.resolve()}
    checked_scopes: list[list[str]] = []
    real_preflight = service_module.check_import_resource_preflight

    def _capture_preflight(paths: list[str]) -> ResourcePreflightResult:
        scope = list(paths)
        checked_scopes.append(scope)
        return real_preflight(scope)

    opened: Counter[Path] = Counter()
    real_path_open = Path.open

    def _observed_open(path: Path, *args, **kwargs):
        resolved = path.resolve()
        if resolved in sidecars:
            opened[resolved] += 1
        return real_path_open(path, *args, **kwargs)

    monkeypatch.setattr(
        service_module,
        "check_import_resource_preflight",
        _capture_preflight,
    )
    monkeypatch.setattr(
        ResourceChecker,
        "get_system_ram_status",
        staticmethod(
            lambda: {
                "available_bytes": 10**12,
                "total_bytes": 10**12,
                "used_bytes": 0,
            }
        ),
    )
    monkeypatch.setattr(Path, "open", _observed_open)

    result = ApplicationService().execute(
        ReviewInterpretationCommand(
            source_path=str(root),
            source_hint="bids",
        ),
    )

    assert result.failed is False
    assert checked_scopes
    admitted = {Path(path).resolve() for path in checked_scopes[0]}
    assert sidecars <= admitted
    assert opened == Counter(dict.fromkeys(sidecars, 2))
    candidate = result.diagnostics["candidate"]
    assert candidate["class_map"] == {}
    [plan] = candidate["label_carrier_plan"]
    # The local field definition replaces the inherited field, including Levels.
    assert plan["selected_label_field_levels_available"] is False
    assert plan["value_decisions"]["left"]["suggested_name"] == "left"
    assert plan["value_decisions"]["left"]["decision"] == "unresolved"
    [run] = result.diagnostics["candidate"]["bids"]["event_validation"]["runs"]
    assert run["event_code_class_map"] == {}
    reader_diagnostics = result.diagnostics["resource_preflight"]["bids_events_json"]
    assert reader_diagnostics == {
        "read_limit_bytes": 1_048_576,
        "bytes_read": sum(path.stat().st_size for path in sidecars),
        "admitted_path_count": 2,
        "cached_path_count": 2,
    }


def test_strict_bids_review_matches_equivalent_lexical_path_spellings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eeg_path = tmp_path / "bids" / "sub-01" / "eeg" / "run_eeg.fif"
    events_path = eeg_path.with_name("run_events.tsv")
    equivalent_eeg = eeg_path.parent / "detour" / ".." / eeg_path.name
    equivalent_events = events_path.parent / "detour" / ".." / events_path.name
    monkeypatch.setattr(
        data_interpretation_bids,
        "_review_one_run",
        lambda **kwargs: (
            {
                "eeg_file": kwargs["eeg_path"],
                "events_file": kwargs["events_path"],
                "event_count": 0,
                "row_evidence": [],
                "placement": {
                    "status": "blocked",
                    "usable_event_count": 0,
                    "excluded_event_count": 0,
                },
                "issues": [
                    {
                        "code": "fixture_issue",
                        "row": None,
                        "message": "fixture issue",
                    }
                ],
                "bids_schema": {"issues": [{"code": "fixture_issue"}]},
            },
            {},
        ),
    )

    review = data_interpretation_bids.review_strict_bids_event_runs(
        bids={
            "is_bids": True,
            "layout": [
                {
                    "file": str(eeg_path),
                    "events_file": str(events_path),
                }
            ],
        },
        selected_eeg_files=[str(equivalent_eeg)],
        label_carrier_plan=[
            {
                "path": str(equivalent_events),
                "selected_target_file": str(equivalent_eeg),
            }
        ],
    )

    assert review.evidence["pairing_issues"] == []
    assert review.evidence["file_mapping"] == {
        str(eeg_path): str(events_path),
    }
    assert review.label_carrier_plan[0]["selected_target_file"] == str(eeg_path)
    assert review.label_carrier_plan[0]["bids_event_review"]["eeg_file"] == str(
        eeg_path
    )
    assert review.label_carrier_plan[0]["bids_event_review"]["events_file"] == str(
        events_path
    )


def test_repeated_bids_preview_bounds_canonicalization_and_freshness_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "bids"
    _eeg_path, events_path = _write_bids_run(root)
    sidecar = events_path.with_suffix(".json")
    sidecar.write_text(
        json.dumps({"trial_type": {"Levels": {"left": "Left hand"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        ResourceChecker,
        "get_system_ram_status",
        staticmethod(
            lambda: {
                "available_bytes": 10**12,
                "total_bytes": 10**12,
                "used_bytes": 0,
            }
        ),
    )
    service = ApplicationService()
    scan = service.execute(ScanSourceCommand(source_path=str(root), source_hint="bids"))
    scan_id = scan.diagnostics["scan_result"]["scan_id"]
    command = PreviewInterpretationCommand(scan_id=scan_id)
    first = service.execute(command)
    assert first.ok

    root_text = str(root.absolute())
    original_resolve = Path.resolve
    original_stat = Path.stat
    original_identity = data_interpretation_resource_reader._current_identity
    original_fingerprint = data_interpretation_content_identity._stable_stream_sha256
    resolve_calls = 0
    stat_calls = 0
    identity_calls = 0
    fingerprint_calls = 0
    identity_leases = 0

    def _is_fixture_path(path: Path) -> bool:
        value = str(path.absolute())
        return value == root_text or value.startswith(root_text + os.sep)

    def _counted_resolve(path: Path, *args, **kwargs):
        nonlocal resolve_calls
        if _is_fixture_path(path):
            resolve_calls += 1
        return original_resolve(path, *args, **kwargs)

    def _counted_stat(path: Path, *args, **kwargs):
        nonlocal stat_calls
        if _is_fixture_path(path):
            stat_calls += 1
        return original_stat(path, *args, **kwargs)

    def _counted_identity(path: Path):
        nonlocal identity_calls
        identity_calls += 1
        return original_identity(path)

    def _counted_fingerprint(path: Path):
        nonlocal fingerprint_calls
        fingerprint_calls += 1
        return original_fingerprint(path)

    original_retain = bids_resources.retain_directory_identity

    def _counted_retain(*args, **kwargs):
        nonlocal identity_leases
        identity_leases += 1
        return original_retain(*args, **kwargs)

    monkeypatch.setattr(Path, "resolve", _counted_resolve)
    monkeypatch.setattr(Path, "stat", _counted_stat)
    monkeypatch.setattr(
        data_interpretation_resource_reader,
        "_current_identity",
        _counted_identity,
    )
    monkeypatch.setattr(
        data_interpretation_content_identity,
        "_stable_stream_sha256",
        _counted_fingerprint,
    )
    monkeypatch.setattr(
        bids_resources,
        "retain_directory_identity",
        _counted_retain,
    )

    repeated = service.execute(command)

    assert repeated.ok
    assert repeated.diagnostics["resource_preflight"]["admission_cache_reused"]
    # Sidecar existence is intentionally rediscovered for each command so a
    # newly added higher-precedence events.json cannot be hidden by the cache.
    assert 0 < identity_leases <= 4
    assert resolve_calls <= 12
    assert stat_calls <= 120
    admitted_path_count = repeated.diagnostics["resource_preflight"][
        "parser_admission"
    ]["admitted_path_count"]
    assert identity_calls <= max(24, admitted_path_count * 16)
    if service_module._stat_change_time_is_reliable():
        assert fingerprint_calls == 0
    else:
        assert fingerprint_calls > 0


def test_repeated_subset_preview_reuses_materialized_scan_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "bids"
    selected_eeg, _selected_events = _write_bids_run(root, run=1)
    _other_eeg, _other_events = _write_bids_run(root, run=2)
    monkeypatch.setattr(
        ResourceChecker,
        "get_system_ram_status",
        staticmethod(
            lambda: {
                "available_bytes": 10**12,
                "total_bytes": 10**12,
                "used_bytes": 0,
            }
        ),
    )
    service = ApplicationService()
    scan = service.execute(ScanSourceCommand(source_path=str(root), source_hint="bids"))
    command = PreviewInterpretationCommand(
        scan_id=scan.diagnostics["scan_result"]["scan_id"],
        choices={"selected_eeg_files": [str(selected_eeg)]},
    )

    first = service.execute(command)
    assert first.ok
    original_resolve_scope = service_module.resolve_interpretation_resource_scope
    scope_resolutions = 0

    def _counted_resolve_scope(*args, **kwargs):
        nonlocal scope_resolutions
        scope_resolutions += 1
        return original_resolve_scope(*args, **kwargs)

    monkeypatch.setattr(
        service_module,
        "discover_source_preflight_scope",
        lambda **_kwargs: pytest.fail("cached subset scope was rediscovered"),
    )
    monkeypatch.setattr(
        service_module,
        "resolve_interpretation_resource_scope",
        _counted_resolve_scope,
    )

    repeated = service.execute(command)

    assert repeated.ok
    assert repeated.diagnostics["resource_preflight"]["admission_cache_reused"]
    assert repeated.diagnostics["candidate"]["selected_eeg_files"] == [
        str(selected_eeg)
    ]
    assert scope_resolutions == 2


def test_new_run_sidecar_after_scan_is_discovered_before_repeated_preview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "bids"
    _eeg_path, events_path = _write_bids_run(root)
    monkeypatch.setattr(
        ResourceChecker,
        "get_system_ram_status",
        staticmethod(
            lambda: {
                "available_bytes": 10**12,
                "total_bytes": 10**12,
                "used_bytes": 0,
            }
        ),
    )
    service = ApplicationService()
    scan = service.execute(ScanSourceCommand(source_path=str(root), source_hint="bids"))
    command = PreviewInterpretationCommand(
        scan_id=scan.diagnostics["scan_result"]["scan_id"]
    )
    first = service.execute(command)
    assert first.ok

    sidecar = events_path.with_suffix(".json")
    sidecar.write_text(
        json.dumps({"trial_type": {"Levels": {"left": "Left hand"}}}),
        encoding="utf-8",
    )

    repeated = service.execute(command)

    assert repeated.ok
    assert repeated.diagnostics["resource_preflight"]["admission_cache_reused"] is False
    [plan] = repeated.diagnostics["candidate"]["label_carrier_plan"]
    assert plan["value_decisions"]["left"]["suggested_name"] == "Left hand"
    assert str(sidecar.resolve()) in {
        row["path"]
        for row in repeated.diagnostics["candidate"]["content_identity"]["files"]
    }


def test_cached_events_json_rechecks_same_size_content_for_each_command(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bids"
    _eeg_path, events_path = _write_bids_run(root)
    sidecar = events_path.with_suffix(".json")
    sidecar.write_text(
        json.dumps({"trial_type": {"Levels": {"left": "Left hand"}}}),
        encoding="utf-8",
    )
    reader = bids_resources.BidsEventsJsonReader.from_paths([str(sidecar)])
    assert reader.read_object(sidecar)["trial_type"]["Levels"]["left"] == ("Left hand")
    reader = reader.for_command()
    changed = sidecar.read_text(encoding="utf-8").replace("Left hand", "Foot hand")
    sidecar.write_text(changed, encoding="utf-8")

    with pytest.raises(
        PreconditionError,
        match="changed after resource admission",
    ):
        reader.read_object(sidecar)


def test_repeated_preview_rehashes_same_size_carrier_after_stat_identity_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "bids"
    _eeg_path, events_path = _write_bids_run(root)
    monkeypatch.setattr(
        ResourceChecker,
        "get_system_ram_status",
        staticmethod(
            lambda: {
                "available_bytes": 10**12,
                "total_bytes": 10**12,
                "used_bytes": 0,
            }
        ),
    )
    service = ApplicationService()
    scan = service.execute(ScanSourceCommand(source_path=str(root), source_hint="bids"))
    scan_id = scan.diagnostics["scan_result"]["scan_id"]
    command = PreviewInterpretationCommand(scan_id=scan_id)
    first = service.execute(command)
    assert first.ok
    interpretation = service.interpretation
    first_candidate = interpretation.state.resolve_candidate(None)
    first_row = next(
        row
        for row in first_candidate.content_identity["files"]
        if row["path"] == str(events_path)
    )
    original_bytes = events_path.read_bytes()
    changed_bytes = original_bytes.replace(b"left", b"foot")
    assert len(changed_bytes) == len(original_bytes)
    events_path.write_bytes(changed_bytes)

    fingerprinted: list[Path] = []
    from XBrainLab.backend.load_data import (
        content_identity as data_interpretation_content_identity,
    )

    original_fingerprint = data_interpretation_content_identity._stable_stream_sha256

    def _observed_fingerprint(path: Path) -> tuple[int, str]:
        fingerprinted.append(path)
        return original_fingerprint(path)

    monkeypatch.setattr(
        data_interpretation_content_identity,
        "_stable_stream_sha256",
        _observed_fingerprint,
    )

    repeated = service.execute(command)

    assert repeated.ok
    assert repeated.diagnostics["resource_preflight"]["admission_cache_reused"] is False
    second_candidate = interpretation.state.resolve_candidate(None)
    second_row = next(
        row
        for row in second_candidate.content_identity["files"]
        if row["path"] == str(events_path)
    )
    assert events_path in fingerprinted
    assert second_row["sha256"] != first_row["sha256"]


def test_events_json_inheritance_stops_at_dataset_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    container = tmp_path / "container"
    root = container / "bids"
    _eeg_path, events_path = _write_bids_run(root, session="01")
    legal_sidecars = {
        events_path.with_suffix(".json"),
        events_path.parent.parent / "task-mi_events.json",
        root / "sub-01" / "events.json",
        root / "events.json",
    }
    outside_sidecars = {
        container / "task-mi_events.json",
        container / "events.json",
    }
    for sidecar in legal_sidecars | outside_sidecars:
        sidecar.write_text("{}", encoding="utf-8")

    candidates = {
        candidate.resolve()
        for candidate in bids_resources.bids_events_json_candidates(events_path)
    }
    checked_scopes: list[list[str]] = []
    real_preflight = service_module.check_import_resource_preflight

    def _capture_preflight(paths: list[str]) -> ResourcePreflightResult:
        scope = list(paths)
        checked_scopes.append(scope)
        return real_preflight(scope)

    opened: Counter[Path] = Counter()
    real_path_open = Path.open

    def _observed_open(path: Path, *args, **kwargs):
        resolved = path.resolve()
        if resolved in legal_sidecars | outside_sidecars:
            opened[resolved] += 1
        return real_path_open(path, *args, **kwargs)

    monkeypatch.setattr(
        service_module,
        "check_import_resource_preflight",
        _capture_preflight,
    )
    monkeypatch.setattr(
        ResourceChecker,
        "get_system_ram_status",
        staticmethod(
            lambda: {
                "available_bytes": 10**12,
                "total_bytes": 10**12,
                "used_bytes": 0,
            }
        ),
    )
    monkeypatch.setattr(Path, "open", _observed_open)

    result = ApplicationService().execute(
        ReviewInterpretationCommand(
            source_path=str(root),
            source_hint="bids",
        ),
    )

    assert result.failed is False
    assert checked_scopes
    admitted = {Path(path).resolve() for path in checked_scopes[0]}
    assert {
        "legal_candidates_preserved": legal_sidecars <= candidates,
        "outside_candidates_excluded": candidates.isdisjoint(outside_sidecars),
        "legal_sidecars_admitted": legal_sidecars <= admitted,
        "outside_sidecars_not_admitted": admitted.isdisjoint(outside_sidecars),
        "legal_sidecars_rechecked": all(opened[path] == 2 for path in legal_sidecars),
        "outside_sidecars_not_read": all(
            opened[path] == 0 for path in outside_sidecars
        ),
    } == {
        "legal_candidates_preserved": True,
        "outside_candidates_excluded": True,
        "legal_sidecars_admitted": True,
        "outside_sidecars_not_admitted": True,
        "legal_sidecars_rechecked": True,
        "outside_sidecars_not_read": True,
    }


def test_events_json_candidates_without_bids_root_stay_local(tmp_path: Path) -> None:
    carrier = tmp_path / "not-bids" / "sub-01" / "eeg" / "task-mi_events.tsv"
    carrier.parent.mkdir(parents=True)
    carrier.write_text("onset\tduration\n0\t1\n", encoding="utf-8")
    carrier.with_suffix(".json").write_text("{}", encoding="utf-8")
    (tmp_path / "task-mi_events.json").write_text("{}", encoding="utf-8")
    (tmp_path / "events.json").write_text("{}", encoding="utf-8")

    candidates = bids_resources.bids_events_json_candidates(carrier)

    assert candidates
    assert {candidate.parent for candidate in candidates} == {carrier.parent}


def test_events_json_candidates_follow_dataset_marker_without_depth_limit(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bids"
    root.mkdir()
    (root / "dataset_description.json").write_text("{}", encoding="utf-8")
    carrier_directory = root.joinpath(*(f"level-{index}" for index in range(10)))
    carrier_directory.mkdir(parents=True)
    carrier = carrier_directory / "task-mi_events.tsv"
    carrier.write_text("onset\tduration\n0\t1\n", encoding="utf-8")
    (root / "task-mi_events.json").write_text("{}", encoding="utf-8")
    (root.parent / "task-mi_events.json").write_text("{}", encoding="utf-8")

    candidates = {
        candidate.resolve()
        for candidate in bids_resources.bids_events_json_candidates(carrier)
    }

    assert (root / "task-mi_events.json").resolve() in candidates
    assert (root.parent / "task-mi_events.json").resolve() not in candidates


def test_oversized_events_json_fails_before_parse_or_state_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "bids"
    _eeg_path, events_path = _write_bids_run(root)
    sidecar = events_path.with_suffix(".json")
    sidecar.write_bytes(
        b'{"padding":"'
        + (b"x" * bids_resources.BIDS_EVENTS_JSON_READ_BUDGET_BYTES)
        + b'"}',
    )
    monkeypatch.setattr(
        service_module,
        "check_import_resource_preflight",
        _safe_preflight,
    )

    result = ApplicationService().execute(
        ReviewInterpretationCommand(
            source_path=str(root),
            source_hint="bids",
        ),
    )

    assert result.failed is True
    diagnostics = result.diagnostics["bids_events_json"]
    assert diagnostics["code"] == "events_json_sidecar_too_large"
    assert diagnostics["path"] == str(sidecar.resolve())
    assert diagnostics["admitted_bytes"] == sidecar.stat().st_size
    assert diagnostics["read_limit_bytes"] == 1_048_576
    assert diagnostics["json_parsing_started"] is False
    assert diagnostics["state_preserved"] is True
    assert result.state.interpretation.has_scan_result is False
    assert result.state.interpretation.has_candidate is False


def test_events_json_growth_after_admission_fails_closed_before_parse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "bids"
    _eeg_path, events_path = _write_bids_run(root)
    sidecar = events_path.with_suffix(".json")
    sidecar.write_text(
        json.dumps({"trial_type": {"Levels": {"left": "Left hand"}}}),
        encoding="utf-8",
    )
    admitted_bytes = sidecar.stat().st_size

    def _admit_then_grow(paths: list[str]) -> ResourcePreflightResult:
        preflight = _safe_preflight(paths)
        with sidecar.open("ab") as handle:
            handle.write(b" ")
        return preflight

    monkeypatch.setattr(
        service_module,
        "check_import_resource_preflight",
        _admit_then_grow,
    )

    result = ApplicationService().execute(
        ReviewInterpretationCommand(
            source_path=str(root),
            source_hint="bids",
        ),
    )

    assert result.failed is True
    diagnostics = result.diagnostics["bids_events_json"]
    assert diagnostics["code"] == "events_json_sidecar_changed_after_admission"
    assert diagnostics["path"] == str(sidecar.resolve())
    assert diagnostics["admitted_bytes"] == admitted_bytes
    assert diagnostics["observed_bytes"] == admitted_bytes + 1
    assert diagnostics["bytes_read"] == 0
    assert diagnostics["json_parsing_started"] is False
    assert diagnostics["state_preserved"] is True
    assert result.state.interpretation.has_scan_result is False
    assert result.state.interpretation.has_candidate is False


def test_events_json_is_accounted_as_scan_metadata_by_ram_preflight(
    tmp_path: Path,
) -> None:
    sidecar = tmp_path / "task-mi_events.json"
    sidecar.write_text(
        json.dumps({"trial_type": {"Levels": {"left": "Left hand"}}}),
        encoding="utf-8",
    )

    estimate = import_resource_estimation.estimate_dataset_ram([str(sidecar)])

    assert estimate["scan_metadata_count"] == 1
    assert estimate["scan_metadata_file_bytes"] == sidecar.stat().st_size
    assert estimate["eeg_path_count"] == 0
    [details] = estimate["files"]
    assert details["resource_kind"] == "scan_metadata"


def test_admitted_events_json_disappearance_does_not_fall_back_silently(
    tmp_path: Path,
) -> None:
    sidecar = tmp_path / "task-mi_events.json"
    sidecar.write_text(
        json.dumps({"trial_type": {"Levels": {"left": "Left hand"}}}),
        encoding="utf-8",
    )
    admitted_bytes = sidecar.stat().st_size
    reader = bids_resources.BidsEventsJsonReader.from_paths([str(sidecar)])
    sidecar.unlink()

    with pytest.raises(PreconditionError) as raised:
        reader.read_object(sidecar)

    diagnostics = raised.value.diagnostics["bids_events_json"]
    assert diagnostics["code"] == "events_json_sidecar_changed_after_admission"
    assert diagnostics["admitted_bytes"] == admitted_bytes
    assert diagnostics["observed_bytes"] is None
    assert diagnostics["json_parsing_started"] is False


def test_standalone_level_lookup_rejects_disappeared_admitted_json(
    tmp_path: Path,
) -> None:
    from XBrainLab.backend.load_data.label_carriers import (
        _bids_event_level_labels,
    )

    carrier = tmp_path / "task-mi_events.tsv"
    carrier.write_text("onset\tduration\ttrial_type\n0\t1\tleft\n", encoding="utf-8")
    sidecar = carrier.with_suffix(".json")
    sidecar.write_text(
        json.dumps({"trial_type": {"Levels": {"left": "Left hand"}}}),
        encoding="utf-8",
    )
    reader = bids_resources.BidsEventsJsonReader.from_paths([str(sidecar)])
    assert _bids_event_level_labels(carrier, "trial_type", sidecar_reader=reader) == {
        "left": "Left hand"
    }
    sidecar.unlink()

    with pytest.raises(PreconditionError) as raised:
        _bids_event_level_labels(carrier, "trial_type", sidecar_reader=reader)

    diagnostics = raised.value.diagnostics["bids_events_json"]
    assert diagnostics["code"] == "events_json_sidecar_changed_after_admission"
    assert diagnostics["json_parsing_started"] is False


def test_reader_rejects_same_size_atomic_replacement_after_admission(
    tmp_path: Path,
) -> None:
    sidecar = tmp_path / "task-mi_events.json"
    sidecar.write_bytes(b'{"a":1}')
    reader = bids_resources.BidsEventsJsonReader.from_paths([str(sidecar)])
    replacement = tmp_path / "replacement.json"
    replacement.write_bytes(b'{"b":2}')
    assert replacement.stat().st_size == sidecar.stat().st_size
    replacement.replace(sidecar)

    with pytest.raises(PreconditionError) as raised:
        reader.read_object(sidecar)

    diagnostics = raised.value.diagnostics["bids_events_json"]
    assert diagnostics["code"] == "events_json_sidecar_changed_after_admission"
    assert diagnostics["admitted_bytes"] == len(b'{"a":1}')
    assert diagnostics["observed_bytes"] == len(b'{"b":2}')
    assert diagnostics["bytes_read"] == 0
    assert diagnostics["json_parsing_started"] is False


def test_reader_rejects_same_size_in_place_replacement_after_admission(
    tmp_path: Path,
) -> None:
    sidecar = tmp_path / "task-mi_events.json"
    sidecar.write_bytes(b'{"a":1}')
    admitted_stat = sidecar.stat()
    reader = bids_resources.BidsEventsJsonReader.from_paths([str(sidecar)])

    with sidecar.open("r+b") as handle:
        handle.write(b'{"b":2}')
        handle.flush()
        os.fsync(handle.fileno())
    os.utime(
        sidecar,
        ns=(admitted_stat.st_atime_ns, admitted_stat.st_mtime_ns + 1_000_000_000),
    )
    assert sidecar.stat().st_size == admitted_stat.st_size

    with pytest.raises(PreconditionError) as raised:
        reader.read_object(sidecar)

    diagnostics = raised.value.diagnostics["bids_events_json"]
    assert diagnostics["code"] == "events_json_sidecar_changed_after_admission"
    assert diagnostics["admitted_bytes"] == len(b'{"a":1}')
    assert diagnostics["observed_bytes"] == len(b'{"b":2}')
    assert diagnostics["bytes_read"] == 0
    assert diagnostics["json_parsing_started"] is False


def test_reader_allows_same_content_when_path_and_handle_metadata_differ(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows path and handle metadata differences do not reject a sidecar."""
    sidecar = tmp_path / "task-mi_events.json"
    sidecar.write_bytes(b'{"a":1}')
    reader = bids_resources.BidsEventsJsonReader.from_paths([str(sidecar)])
    original_stat = sidecar.stat()

    def _metadata_stat(*, device: int, inode: int, timestamp: int) -> SimpleNamespace:
        return SimpleNamespace(
            st_mode=original_stat.st_mode,
            st_size=original_stat.st_size,
            st_dev=device,
            st_ino=inode,
            st_mtime_ns=timestamp,
            st_ctime_ns=timestamp + 1,
        )

    path_stat = _metadata_stat(device=1, inode=2, timestamp=3)
    handle_stat = _metadata_stat(device=4, inode=5, timestamp=6)
    real_stat = Path.stat

    def _path_stat(path: Path, *args: object, **kwargs: object) -> object:
        if path == sidecar:
            return path_stat
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _path_stat)
    monkeypatch.setattr(os, "fstat", lambda _descriptor: handle_stat)

    assert reader.read_object(sidecar) == {"a": 1}


def test_reader_content_hash_rejects_same_size_change_after_admission(
    tmp_path: Path,
) -> None:
    sidecar = tmp_path / "task-mi_events.json"
    sidecar.write_bytes(b'{"a":1}')
    reader = bids_resources.BidsEventsJsonReader.from_paths([str(sidecar)])
    sidecar.write_bytes(b'{"b":2}')

    with pytest.raises(PreconditionError) as raised:
        reader.read_object(sidecar)

    diagnostics = raised.value.diagnostics["bids_events_json"]
    assert diagnostics["code"] == "events_json_sidecar_changed_after_admission"
    assert diagnostics["changed_identity_fields"] == ["content_sha256"]
    assert diagnostics["json_parsing_started"] is False


def test_reader_reads_unchanged_admitted_object_once_within_shared_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sidecar = tmp_path / "task-mi_events.json"
    encoded = b'{"trial_type":{"Description":"Movement class"}}'
    sidecar.write_bytes(encoded)
    reader = bids_resources.BidsEventsJsonReader.from_paths([str(sidecar)])
    real_open = Path.open
    opens = 0

    def _counted_open(path: Path, *args, **kwargs):
        nonlocal opens
        if path.resolve() == sidecar.resolve():
            opens += 1
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _counted_open)

    expected = {"trial_type": {"Description": "Movement class"}}
    first = reader.read_object(sidecar)
    assert first == expected
    first["trial_type"]["Description"] = "caller mutation"
    second = reader.read_object(sidecar)
    next_command = reader.for_command()
    third = next_command.read_object(sidecar)

    assert second == expected
    assert third == expected
    assert second is not first
    assert third is not second
    assert second["trial_type"] is not third["trial_type"]
    assert opens == 2
    assert reader.diagnostics() == {
        "read_limit_bytes": bids_resources.BIDS_EVENTS_JSON_READ_BUDGET_BYTES,
        "bytes_read": len(encoded),
        "admitted_path_count": 1,
        "cached_path_count": 1,
    }
    assert next_command.diagnostics() == {
        "read_limit_bytes": bids_resources.BIDS_EVENTS_JSON_READ_BUDGET_BYTES,
        "bytes_read": len(encoded),
        "admitted_path_count": 1,
        "cached_path_count": 1,
    }


def test_reader_budget_and_dataset_root_inheritance_remain_bounded(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bids"
    root.mkdir()
    (root / "dataset_description.json").write_text("{}", encoding="utf-8")
    events_path = root / "sub-01" / "eeg" / "sub-01_task-mi_events.tsv"
    events_path.parent.mkdir(parents=True)
    events_path.write_text("onset\tduration\n0\t1\n", encoding="utf-8")
    root_sidecar = root / "task-mi_events.json"
    root_sidecar.write_bytes(
        b" " * (bids_resources.BIDS_EVENTS_JSON_READ_BUDGET_BYTES + 1)
    )

    candidates = bids_resources.bids_events_json_candidates(events_path)

    assert root_sidecar in candidates
    assert all(
        candidate == root or root in candidate.parents for candidate in candidates
    )
    with pytest.raises(PreconditionError) as raised:
        bids_resources.BidsEventsJsonReader.from_paths([str(root_sidecar)])
    diagnostics = raised.value.diagnostics["bids_events_json"]
    assert diagnostics["code"] == "events_json_sidecar_too_large"
    assert diagnostics["read_limit_bytes"] == 1_048_576
