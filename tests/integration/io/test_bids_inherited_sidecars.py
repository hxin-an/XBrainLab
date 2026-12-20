"""Inherited TSVs must preserve actual signal, labels and replay semantics."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path

import numpy as np
import pytest

from tests.integration.data_interpretation_support import (
    check_bids_recipe_roundtrip,
    execute_ok,
    inherited_flash_dataset,
    preview_bids,
)
from XBrainLab.backend.application import (
    ApplicationService,
    ApplyInterpretationCommand,
    ScanSourceCommand,
    ValidateInterpretationCommand,
)
from XBrainLab.backend.application.epoch_context import EPOCH_HINT_KEY


@pytest.mark.parametrize(
    ("rates", "sample_index"),
    [((100.0,), False), ((100.0, 100.0), False), ((100.0, 200.0), True)],
    ids=["single", "shared", "shared-sample-index"],
)
def test_inherited_tsv_apply_and_fresh_recipe_preserve_signal_and_events(
    tmp_path, rates, sample_index
):
    root, recordings, choices, waveform, _channels = inherited_flash_dataset(
        tmp_path, multiple=len(rates) > 1
    )
    if sample_index:
        second = recordings[1]
        second.write_text(
            second.read_text(encoding="utf-8").replace(
                "SamplingInterval=10000", "SamplingInterval=5000"
            ),
            encoding="utf-8",
        )
        events = root / "task-cvep_events.tsv"
        events.write_text(
            "onset\tduration\ttrial_id\tsample\n1\t0\t0\t100\n3\t0\t1\t300\n",
            encoding="utf-8",
        )
        choices["label_carrier_choices"][str(events)].update(
            anchor="sample",
            time_model="sample_index",
            sample_index_base="zero_based",
            sample_index_origin="recording_relative",
        )
    source_count = 2 if sample_index else 4
    excluded = source_count - 2

    def check(service, applied):
        placement = applied.diagnostics["label_apply"]["bids_placement"]
        assert {row["eeg_file"] for row in placement} == {
            str(path) for path in recordings
        }
        for row in placement:
            assert row["source_event_count"] == source_count
            assert row["usable_event_count"] == 2
            assert row["excluded_event_count"] == excluded
        for loaded, rate in zip(service.study.loaded_data_list, rates, strict=True):
            raw = loaded.get_mne()
            assert raw.info["sfreq"] == rate
            assert raw.get_channel_types() == ["eeg", "eog"]
            assert raw.info["bads"] == ["C4"]
            np.testing.assert_allclose(raw.get_data(), waveform, rtol=1e-7, atol=0)
            events, classes = loaded.get_event_list()
            assert events[:, [0, 2]].tolist() == [[100, 1], [300, 2]]
            assert classes == {"Target 0": 1, "Target 1": 2}
            hint = loaded.get_runtime_detail(EPOCH_HINT_KEY)
            assert hint["placement_event_count"] == 2
            assert hint["excluded_event_count"] == excluded

    check_bids_recipe_roundtrip(root, choices, tmp_path / "recipe.json", check)


@pytest.mark.parametrize("change", ["modify", "add_override"])
def test_inherited_channel_change_after_validation_cannot_publish(
    tmp_path: Path, change: str
) -> None:
    root, recordings, choices, _waveform, channels = inherited_flash_dataset(tmp_path)
    with closing(ApplicationService()) as service:
        preview_bids(service, root, choices)
        validated = service.execute(ValidateInterpretationCommand())
        assert not validated.state.interpretation.blocked_reasons
        if change == "add_override":
            channels = recordings[0].with_name("sub-01_task-cvep_channels.tsv")
        channels.write_text(
            "name\ttype\tunits\tstatus\nC3\tEEG\tuV\tgood\nC4\tEEG\tuV\tgood\n",
            encoding="utf-8",
        )
        applied = service.execute(ApplyInterpretationCommand(confirmed=True))
        assert not applied.ok
        assert not service.study.loaded_data_list


def test_ambiguous_channels_are_blocked_before_apply(tmp_path: Path) -> None:
    root, _recordings, choices, _waveform, channels = inherited_flash_dataset(tmp_path)
    (root / "channels.tsv").write_bytes(channels.read_bytes())
    with closing(ApplicationService()) as service:
        execute_ok(
            service, ScanSourceCommand(str(root), source_hint="auto", catalog_only=True)
        )
        preview_bids(service, root, choices)
        validated = service.execute(ValidateInterpretationCommand())
        assert any(
            "ambiguous" in reason
            for reason in validated.state.interpretation.blocked_reasons
        )
        assert not service.execute(ApplyInterpretationCommand(confirmed=True)).ok
        assert not service.study.loaded_data_list
