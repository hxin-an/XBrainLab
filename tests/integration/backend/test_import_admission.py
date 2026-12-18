"""Real BIDS and external label readers must respect resource admission."""

from __future__ import annotations

from unittest.mock import Mock

import numpy as np
import pytest
from scipy.io import savemat

from tests.integration.backend.interpretation_inputs import (
    _apply_synthetic_internal_event_interpretation,
)
from tests.integration.backend.training_inputs import (
    write_synthetic_raw_fif,
)
from tests.interpretation_choices import class_value_decisions
from XBrainLab.backend.application import (
    ApplyInterpretationCommand,
    ImportRecipe,
    PreviewInterpretationCommand,
    ReloadInterpretationRecipeCommand,
    ReviewInterpretationCommand,
    ScanSourceCommand,
    resource_guard,
)
from XBrainLab.backend.application import (
    data_interpretation_resources as resources,
)
from XBrainLab.backend.load_data import bids as data_interpretation_bids
from XBrainLab.backend.load_data import label_loader, label_observations
from XBrainLab.backend.load_data import metadata as data_interpretation_metadata
from XBrainLab.backend.load_data.parsed_cache import (
    default_parsed_content_cache,
)


def _write_resource_preflight_bids_fixture(tmp_path):
    bids_root = tmp_path / "resource_bids"
    eeg_dir = bids_root / "sub-01" / "eeg"
    eeg_dir.mkdir(parents=True)
    (bids_root / "dataset_description.json").write_text(
        '{"Name":"Resource preflight","BIDSVersion":"1.10.0"}',
        encoding="utf-8",
    )
    participants = bids_root / "participants.tsv"
    participants.write_text("participant_id\nsub-01\n", encoding="utf-8")
    eeg_path = eeg_dir / "sub-01_task-mi_eeg.fif"
    events_path = eeg_dir / "sub-01_task-mi_events.tsv"
    channels = eeg_dir / "sub-01_task-mi_channels.tsv"
    eeg_path.write_bytes(b"header only")
    events_path.write_text("onset\ttrial_type\n0\tleft\n", encoding="utf-8")
    channels.write_text("name\tstatus\nC3\tgood\n", encoding="utf-8")
    return bids_root, eeg_path, events_path, participants, channels


def _observe_reader(monkeypatch, module, name):
    reader = Mock(wraps=getattr(module, name))
    monkeypatch.setattr(module, name, reader)
    return reader


def test_public_scan_is_shallow_at_one_byte_and_preview_materializes_after_admission(
    tmp_path,
    monkeypatch,
    service,
):
    bids_root, _eeg_path, events_path, _participants, _channels = (
        _write_resource_preflight_bids_fixture(tmp_path)
    )
    external_mat = tmp_path / "external-labels.mat"
    savemat(external_mat, {"classlabel": np.array([1, 2])})
    monkeypatch.setattr(resource_guard, "available_ram_bytes", lambda: 1)
    read_tsv = _observe_reader(
        monkeypatch, data_interpretation_metadata, "_read_tsv_rows"
    )
    read_events = _observe_reader(
        monkeypatch, data_interpretation_bids, "_read_events_rows"
    )
    loadmat = _observe_reader(monkeypatch, label_observations, "loadmat")

    scan_result = service.execute(
        ScanSourceCommand(
            source_path=str(bids_root),
            source_hint="bids",
            label_sources=[str(external_mat)],
        ),
    )

    assert scan_result.ok is True
    shallow = scan_result.diagnostics["scan_result"]
    assert shallow["bids"]["metadata_materialized"] is False
    assert shallow["bids"]["participants"] == []
    assert shallow["bids"]["events_files"] == [str(events_path.resolve())]
    assert str(external_mat.resolve()) in shallow["label_carriers"]
    assert scan_result.state.interpretation.has_scan_result is True
    assert scan_result.state.interpretation.has_preview is False
    read_tsv.assert_not_called()
    read_events.assert_not_called()
    loadmat.assert_not_called()

    monkeypatch.setattr(resource_guard, "available_ram_bytes", lambda: 1_000_000_000)
    preview_result = service.execute(
        PreviewInterpretationCommand(
            choices={"excluded_label_carriers": [str(external_mat.resolve())]},
        ),
    )

    assert preview_result.ok is True
    assert (
        preview_result.diagnostics["preview"]["bids"]["metadata_materialized"] is True
    )
    assert preview_result.diagnostics["preview"]["bids"]["participant_count"] == 1
    read_tsv.assert_called()
    read_events.assert_called()
    loadmat.assert_not_called()


@pytest.mark.parametrize("workflow", ["preview", "review"])
def test_bids_description_payload_is_parsed_only_after_resource_admission(
    tmp_path,
    monkeypatch,
    workflow,
    service,
):
    default_parsed_content_cache().clear()
    bids_root, _eeg_path, _events_path, _participants, _channels = (
        _write_resource_preflight_bids_fixture(tmp_path)
    )
    description = (bids_root / "dataset_description.json").resolve()
    ordering = []
    real_json_loads = data_interpretation_metadata.json.loads
    real_preflight = resources.check_import_resource_preflight

    def _observed_loads(payload, *args, **kwargs):
        payload_text = (
            payload.decode("utf-8", errors="ignore")
            if isinstance(payload, bytes)
            else str(payload)
        )
        if "Resource preflight" in payload_text:
            ordering.append("description:json.loads")
        return real_json_loads(payload, *args, **kwargs)

    def _observed_preflight(paths):
        ordering.append("resource:admission")
        return real_preflight(paths)

    monkeypatch.setattr(data_interpretation_metadata.json, "loads", _observed_loads)
    monkeypatch.setattr(
        resources, "check_import_resource_preflight", _observed_preflight
    )
    if workflow == "preview":
        scan_result = service.execute(
            ScanSourceCommand(source_path=str(bids_root), source_hint="bids"),
        )
        assert scan_result.ok is True
        assert ordering == ["resource:admission"]
        ordering.clear()
        result = service.execute(PreviewInterpretationCommand())
    else:
        result = service.execute(
            ReviewInterpretationCommand(
                source_path=str(bids_root),
                source_hint="bids",
            ),
        )

    assert result.ok is True
    cache_reused = bool(
        result.diagnostics["resource_preflight"].get("admission_cache_reused")
    )
    if workflow == "preview":
        assert cache_reused is True
        assert "resource:admission" not in ordering
    else:
        assert cache_reused is False
        assert ordering[0] == "resource:admission"
    assert ordering.count("description:json.loads") == 1
    if workflow == "review":
        assert ordering.index("description:json.loads") > ordering.index(
            "resource:admission"
        )


@pytest.mark.parametrize("suffix", [".mat", ".csv"])
def test_application_service_resource_block_precedes_real_label_loader_and_mutation(
    tmp_path,
    monkeypatch,
    suffix,
    service,
):
    eeg_path = write_synthetic_raw_fif(tmp_path)
    label_path = tmp_path / f"synthetic_raw{suffix}"
    if suffix == ".mat":
        savemat(label_path, {"classlabel": np.tile(np.array([1, 2]), 6)})
    else:
        label_path.write_text(
            "onset,classlabel\n0.5,left\n1.5,right\n",
            encoding="utf-8",
        )
    # Simulate pressure after review in both the cache check and fresh admission.
    available = 1_000_000_000
    monkeypatch.setattr(resource_guard, "available_ram_bytes", lambda: available)
    monkeypatch.setattr(resources, "available_ram_bytes", lambda: available)
    initial_load = _apply_synthetic_internal_event_interpretation(service, eeg_path)
    assert initial_load.ok is True
    raw_before = initial_load.state.raw
    dataset_before = initial_load.state.dataset

    choices = {}
    if suffix == ".mat":
        choices = {
            "selected_eeg_files": [str(eeg_path)],
            "label_carrier_choices": {
                str(label_path): {
                    "label_field": "classlabel",
                    "target_event_codes": ["left", "right"],
                    "placement_method": "eeg_event",
                    "time_model": "trial_order",
                    "granularity": "trial",
                    "value_decisions": class_value_decisions(
                        {"1": "left", "2": "right"}
                    ),
                }
            },
        }
    review = service.execute(
        ReviewInterpretationCommand(
            source_path=str(eeg_path),
            label_sources=[str(label_path)],
            choices=choices,
        ),
    )

    assert review.ok is True
    assert review.state.raw == raw_before
    assert review.state.dataset == dataset_before
    available = 1_000_000
    loader = _observe_reader(monkeypatch, label_loader, "load_label_file")

    result = service.execute(ApplyInterpretationCommand(confirmed=True))

    assert result.failed is True
    assert result.diagnostics["resource_preflight"]["risk_level"] == "blocking"
    loader.assert_not_called()
    assert result.state.raw == raw_before
    assert result.state.dataset == dataset_before
    assert result.state.interpretation.has_scan_result is True
    assert (
        result.state.interpretation.latest_interpretation_id
        == initial_load.state.interpretation.latest_interpretation_id
    )


@pytest.mark.parametrize(
    ("command_kind", "large_metadata_kind"),
    [("review", "participants"), ("reload", "channels")],
)
def test_application_service_bids_scan_metadata_is_admitted_in_source_order(
    tmp_path,
    monkeypatch,
    command_kind,
    large_metadata_kind,
    service,
):
    bids_root, eeg_path, events_path, participants, channels = (
        _write_resource_preflight_bids_fixture(tmp_path)
    )
    large_path = participants if large_metadata_kind == "participants" else channels
    with large_path.open("ab") as handle:
        handle.truncate(2_000_000)
    monkeypatch.setattr(resource_guard, "available_ram_bytes", lambda: 100_000_000)
    read_paths = []
    real_read_tsv = data_interpretation_metadata._read_tsv_rows

    def _observed_read_tsv(path):
        read_paths.append(path)
        return real_read_tsv(path)

    monkeypatch.setattr(
        data_interpretation_metadata, "_read_tsv_rows", _observed_read_tsv
    )
    if command_kind == "review":
        command = ReviewInterpretationCommand(
            source_path=str(bids_root),
            source_hint="bids",
        )
    else:
        recipe_path = tmp_path / "resource-recipe.json"
        ImportRecipe(
            recipe_id="resource-recipe",
            interpretation_id="interpretation-1",
            source_path=str(bids_root),
            source_kind="bids",
            selected_eeg_files=[str(eeg_path)],
            label_carriers=[str(events_path)],
        ).write_json(str(recipe_path))
        command = ReloadInterpretationRecipeCommand(recipe_path=str(recipe_path))

    result = service.execute(command)

    assert result.failed is True
    assert result.diagnostics["resource_preflight"]["risk_level"] == "blocking"
    assert str(large_path.resolve()) in {
        item["path"] for item in result.diagnostics["resource_preflight"]["files"]
    }
    assert read_paths == []
    assert result.state.raw.loaded is False
    assert result.state.raw.count == 0
    assert result.state.dataset.available is False
    assert result.state.dataset.count == 0
    assert result.state.interpretation.has_scan_result is False
