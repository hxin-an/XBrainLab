"""Guarded reads and cache freshness."""

from __future__ import annotations

import json
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tests.interpretation_choices import class_value_decisions
from tests.unit.backend.application.discovery_commands import (
    run_discovery,
)
from tests.unit.backend.application.interpretation_service_support import (
    _CANDIDATE_BUILDER,
    _blocked_before,
    _discovery_payload,
    _record_preflight_scopes,
    _reload,
    _scan_recording_with_labels,
    _service,
    _set_import_ram,
    _warn_for,
    _write_recipe,
)
from tests.unit.backend.load_data.interpretation_fixtures import (
    write_opaque_compressed_set,
)
from XBrainLab.backend.application import (
    data_interpretation_resources as resources,
)
from XBrainLab.backend.application import data_interpretation_review as review_module
from XBrainLab.backend.application import (
    resource_guard,
)
from XBrainLab.backend.application.commands import (
    ApplyInterpretationCommand,
    PreviewInterpretationCommand,
    ReviewInterpretationCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.backend.application.errors import (
    ApplicationError,
)
from XBrainLab.backend.load_data import scan as scan_module


def test_review_blocks_external_label_before_candidate_materialization(
    tmp_path, monkeypatch
):
    eeg_dir = tmp_path / "eeg"
    label_dir = tmp_path / "labels"
    eeg_dir.mkdir()
    label_dir.mkdir()
    eeg_path = eeg_dir / "subject.fif"
    label_path = label_dir / "subject.mat"
    eeg_path.write_bytes(b"header only")
    label_path.write_bytes(b"large external label carrier")
    command = ReviewInterpretationCommand(
        source_path=str(eeg_path), label_sources=[str(label_dir)]
    )
    service = _service()
    diagnostics = _blocked_before(
        monkeypatch, _CANDIDATE_BUILDER, 64, partial(run_discovery, service, command)
    )
    assert diagnostics["eeg_path_count"] == 1
    assert diagnostics["label_carrier_count"] == 1
    assert diagnostics["label_carrier_file_bytes"] == label_path.stat().st_size


@pytest.fixture
def large_mat(tmp_path):
    eeg = tmp_path / "subject.fif"
    label = tmp_path / "subject.mat"
    eeg.write_bytes(b"header only")
    with label.open("wb") as handle:
        handle.truncate(1_000_000)
    return eeg, label


def test_review_blocking_mat_preflight_runs_before_loadmat(large_mat, monkeypatch):
    eeg, label = large_mat
    service = _service()
    command = ReviewInterpretationCommand(
        source_path=str(eeg), label_sources=[str(label)]
    )

    def review():
        eeg_only = resource_guard.check_import_resource_preflight([str(eeg)])
        assert eeg_only.risk_level is resource_guard.ResourceRiskLevel.SAFE
        run_discovery(service, command)

    diagnostics = _blocked_before(
        monkeypatch,
        "XBrainLab.backend.load_data.label_observations.loadmat",
        10_000_000,
        review,
    )
    assert diagnostics["label_carrier_count"] == 1
    assert diagnostics["label_carrier_working_set_bytes"] > label.stat().st_size


@pytest.fixture
def bids_recording(tmp_path):
    root = tmp_path / "bids"
    folder = root / "sub-01" / "eeg"
    folder.mkdir(parents=True)
    (root / "dataset_description.json").write_text(
        json.dumps({"Name": "Resource preflight", "BIDSVersion": "1.9.0"}),
        encoding="utf-8",
    )
    eeg = folder / "sub-01_task-mi_eeg.fif"
    events = folder / "sub-01_task-mi_events.tsv"
    eeg.write_bytes(b"header only")
    events.write_text("onset\ttrial_type\n0\tleft\n", encoding="utf-8")
    return root, eeg, events


@pytest.mark.parametrize("scan_only", [False, True])
def test_non_bids_reviews_do_not_evict_an_existing_bids_review(
    bids_recording, tmp_path, scan_only
):
    service = _service()

    def review(path):
        return _discovery_payload(
            service,
            ReviewInterpretationCommand(
                source_path=str(path), source_hint="bids", choices={"skip_labels": True}
            ),
        )["candidate"]

    original = review(bids_recording[0])
    assert original["bids"]["is_bids"]
    for n in range(4):
        root = tmp_path / f"folder{n}"
        root.mkdir()
        (root / "subject.fif").write_bytes(b"header")
        if scan_only:
            result = _discovery_payload(
                service, ScanSourceCommand(source_path=str(root), source_hint="bids")
            )["scan_result"]
        else:
            result = review(root)
        assert not result["bids"]["is_bids"]
    validation = _discovery_payload(
        service, ValidateInterpretationCommand(candidate_id=original["candidate_id"])
    )["validation_decision"]
    assert validation["decision"] != "blocked", validation["blocked_reasons"]


def test_review_blocking_bids_preflight_runs_before_events_materialization(
    bids_recording, monkeypatch
):
    root, _, events = bids_recording
    events.write_text("onset\tduration\ttrial_type\n", encoding="utf-8")
    with events.open("ab") as handle:
        handle.truncate(1_000_000)
    service = _service()
    command = ReviewInterpretationCommand(source_path=str(root), source_hint="bids")
    diagnostics = _blocked_before(
        monkeypatch,
        "XBrainLab.backend.load_data.bids._read_events_rows",
        10_000_000,
        partial(run_discovery, service, command),
    )
    assert diagnostics["label_carrier_count"] == 1
    assert diagnostics["label_carrier_file_bytes"] == events.stat().st_size


@pytest.mark.parametrize(
    "scenario", ["participants", "participants_warm_cache", "reload_channels"]
)
def test_bids_metadata_blocked_before_scan_tsv_materialization(
    bids_recording, monkeypatch, scenario, tmp_path
):
    root, eeg, events = bids_recording
    service = _service()
    if scenario == "reload_channels":
        metadata = eeg.with_name("sub-01_task-mi_channels.tsv")
        metadata.write_text("name\tstatus\n", encoding="utf-8")
        recipe = _write_recipe(
            tmp_path,
            eeg,
            source_path=str(root),
            source_kind="bids",
            label_carriers=[str(events)],
        )

        action = partial(_reload, service, recipe)
    else:
        command = ReviewInterpretationCommand(source_path=str(root), source_hint="bids")
        if scenario == "participants_warm_cache":
            run_discovery(service, command)
            repeated = _discovery_payload(service, command)
            assert repeated["resource_preflight"]["admission_cache_reused"] is True
        metadata = root / "participants.tsv"
        metadata.write_text("participant_id\n", encoding="utf-8")

        action = partial(run_discovery, service, command)
    with metadata.open("ab") as handle:
        handle.truncate(2_000_000)
    diagnostics = _blocked_before(
        monkeypatch,
        "XBrainLab.backend.load_data.metadata._read_tsv_rows",
        100_000_000,
        action,
    )
    assert diagnostics["scan_metadata_count"] == 2
    assert str(metadata.resolve()) in {item["path"] for item in diagnostics["files"]}


def test_review_keeps_preflight_bids_summary_separate_from_admitted_materialization(
    bids_recording, monkeypatch
):
    bids_root, eeg_path, events_path = bids_recording
    participants = bids_root / "participants.tsv"
    participants.write_text("participant_id\tage\nsub-01\t25\n", encoding="utf-8")
    channels_path = eeg_path.with_name("sub-01_task-mi_channels.tsv")
    events_path.write_text(
        "onset\tduration\ttrial_type\n0\t1\tleft\n", encoding="utf-8"
    )
    channels_path.write_text("name\tstatus\nCz\tgood\n", encoding="utf-8")
    summaries: list[tuple[bool, bool]] = []
    original_summary = scan_module._bids_summary

    def _tracked_summary(*args: Any, **kwargs: Any) -> dict[str, Any]:
        summaries.append(
            (
                bool(kwargs.get("materialize")),
                kwargs.get("metadata_file_guard") is not None,
            )
        )
        return original_summary(*args, **kwargs)

    monkeypatch.setattr(scan_module, "_bids_summary", _tracked_summary)
    service = _service()

    payload = _discovery_payload(
        service,
        ReviewInterpretationCommand(
            source_path=str(bids_root),
            source_hint="bids",
            choices={
                "label_carrier_choices": {
                    str(events_path.resolve()): {
                        "label_field": "trial_type",
                        "anchor": "onset",
                        "time_model": "seconds",
                        "granularity": "trial",
                        "value_decisions": class_value_decisions({"left": "left"}),
                    },
                },
            },
        ),
    )

    assert summaries == [(False, False), (True, True)]
    assert payload["scan_result"]["bids"]["metadata_materialized"] is True
    assert payload["scan_result"]["bids"]["participants"] == [
        {"participant_id": "sub-01", "age": "25"}
    ]


def test_preview_blocks_external_label_before_candidate_materialization(
    large_mat, monkeypatch
):
    eeg, label = large_mat
    service = _service()
    run_discovery(
        service, ScanSourceCommand(source_path=str(eeg), label_sources=[str(label)])
    )
    diagnostics = _blocked_before(
        monkeypatch,
        _CANDIDATE_BUILDER,
        10_000_000,
        lambda: run_discovery(service, PreviewInterpretationCommand()),
    )
    assert diagnostics["label_carrier_count"] == 1


def test_preview_blocks_unbounded_compressed_set_before_internal_event_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_path = write_opaque_compressed_set(tmp_path)
    service = _service()
    run_discovery(
        service, ScanSourceCommand(source_path=str(set_path), source_hint="file")
    )
    command = PreviewInterpretationCommand(choices={"label_carrier": "embedded_events"})
    diagnostics = _blocked_before(
        monkeypatch,
        _CANDIDATE_BUILDER,
        10**12,
        partial(run_discovery, service, command),
    )
    assert diagnostics["files"][0]["size_bound_known"] is False


def test_preview_skip_labels_excludes_carrier_from_resource_scope(
    large_mat, monkeypatch
):
    eeg_path, label_path = large_mat
    service = _scan_recording_with_labels(eeg_path, label_path)
    monkeypatch.setattr(resource_guard, "available_ram_bytes", lambda: 10_000_000)

    payload = _discovery_payload(
        service,
        PreviewInterpretationCommand(choices={"skip_labels": True}),
    )

    assert payload["resource_preflight"]["risk_level"] == "safe"
    assert payload["resource_preflight"]["label_carrier_count"] == 0
    assert payload["candidate"]["label_carriers"] == []


@pytest.mark.parametrize(
    "changed", [False, True], ids=["unchanged", "same-size-rewrite"]
)
def test_repeated_preview_rechecks_source_identity(tmp_path, monkeypatch, changed):
    eeg_path = tmp_path / "sub-01_task-mi_raw.fif"
    eeg_path.write_bytes(b"first EEG header")
    service = _service()
    run_discovery(service, ScanSourceCommand(source_path=str(eeg_path)))
    choices = {"selected_eeg_files": [str(eeg_path.resolve())]}
    run_discovery(service, PreviewInterpretationCommand(choices=choices))
    scopes = _record_preflight_scopes(monkeypatch)
    if changed:
        eeg_path.write_bytes(b"other EEG header")
    payload = _discovery_payload(service, PreviewInterpretationCommand(choices=choices))
    assert len(scopes) == int(changed)
    assert payload["resource_preflight"]["admission_cache_reused"] is (not changed)


@pytest.mark.parametrize("change", ["low_ram", "unreliable_ctime", "extra_recording"])
def test_apply_rechecks_resources_when_safe_review_no_longer_applies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    eeg_path = tmp_path / "sub-01_task-mi_raw.fif"
    eeg_path.write_bytes(b"stable EEG header")
    extra_path = tmp_path / "sub-01_task-mi_run-02_raw.fif"
    if change == "extra_recording":
        extra_path.write_bytes(b"different EEG header")
    service = _service()
    run_discovery(
        service,
        ReviewInterpretationCommand(
            source_path=str(eeg_path),
            choices={"selected_eeg_files": [str(eeg_path.resolve())]},
        ),
    )
    candidate = service.state.resolve_candidate(None)
    command = ApplyInterpretationCommand(candidate_id=candidate.candidate_id)
    scopes = _record_preflight_scopes(monkeypatch)
    if change == "low_ram":
        _set_import_ram(monkeypatch, 1)
        with pytest.raises(ApplicationError) as rejected:
            service._resolve_apply_resource_preflight(
                command=command, candidate=candidate
            )
        assert (
            rejected.value.diagnostics["resource_preflight"]["risk_level"] == "blocking"
        )
    else:
        if change == "unreliable_ctime":
            monkeypatch.setattr(
                resources, "stat_change_time_is_reliable", lambda: False
            )
        else:
            candidate = replace(
                candidate,
                selected_eeg_files=[
                    *candidate.selected_eeg_files,
                    str(extra_path.resolve()),
                ],
            )
        preflight, reused = service._resolve_apply_resource_preflight(
            command=command, candidate=candidate
        )
        assert preflight.risk_level is resource_guard.ResourceRiskLevel.SAFE
        assert reused is False
    assert len(scopes) == 1


def test_first_safe_preview_reuses_matching_scan_admission(bids_recording, monkeypatch):
    bids_root, eeg_path, events_path = bids_recording
    eeg_path.write_bytes(b"stable EEG header")
    events_path.write_text(
        "onset\tduration\ttrial_type\n0\t1\tleft\n",
        encoding="utf-8",
    )
    service = _service()
    run_discovery(
        service, ScanSourceCommand(source_path=str(bids_root), source_hint="bids")
    )
    scopes = _record_preflight_scopes(monkeypatch)
    monkeypatch.setattr(
        review_module,
        "discover_source_preflight_scope",
        lambda **_kwargs: pytest.fail("matching BIDS scan scope was rediscovered"),
    )

    payload = _discovery_payload(
        service,
        PreviewInterpretationCommand(
            choices={"selected_eeg_files": [str(eeg_path.resolve())]}
        ),
    )

    assert len(scopes) == 0
    assert payload["resource_preflight"]["admission_cache_reused"] is True


def test_scan_does_not_cache_warning_resource_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    eeg_path = tmp_path / "sub-01_task-mi_raw.fif"
    eeg_path.write_bytes(b"stable EEG header")
    service = _service()
    _warn_for(monkeypatch, eeg_path)
    scopes = _record_preflight_scopes(monkeypatch)
    run_discovery(service, ScanSourceCommand(source_path=str(eeg_path)))

    with pytest.raises(resource_guard.ResourceConfirmationRequiredError):
        run_discovery(
            service,
            PreviewInterpretationCommand(
                choices={"selected_eeg_files": [str(eeg_path.resolve())]}
            ),
        )

    assert len(scopes) == 2


@pytest.mark.parametrize("reliable", [False, True])
def test_preview_reuses_hash_only_with_reliable_change_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reliable: bool
) -> None:
    from XBrainLab.backend.load_data import content_identity

    eeg = tmp_path / "Run_raw.fif"
    eeg.write_bytes(b"stable EEG header")
    service = _service()
    run_discovery(service, ScanSourceCommand(source_path=str(eeg)))
    monkeypatch.setattr(resources, "stat_change_time_is_reliable", lambda: reliable)
    command = PreviewInterpretationCommand(choices={"selected_eeg_files": [str(eeg)]})
    first = _discovery_payload(service, command)
    alias = eeg.with_name(eeg.name.upper())
    if alias.exists() and alias.samefile(eeg):
        command = PreviewInterpretationCommand(
            choices={"selected_eeg_files": [str(alias)]}
        )
    with patch.object(
        content_identity,
        "_stable_stream_sha256",
        wraps=content_identity._stable_stream_sha256,
    ) as digest:
        second = _discovery_payload(service, command)
    assert second["resource_preflight"]["admission_cache_reused"]
    assert second["preview"]["content_identity"] == first["preview"]["content_identity"]
    assert digest.call_count == int(not reliable)
