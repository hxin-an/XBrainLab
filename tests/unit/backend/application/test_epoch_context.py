from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from tests.unit.backend.application.preprocess_test_support import _minimal_raw
from XBrainLab.backend.application.epoch_context import (
    EpochContextAvailabilityCode,
    EpochWindowMode,
    build_epoching_context,
    validated_epoch_context_availability,
    validated_epoch_window_mode,
)


def _recording(events, event_id, hint=None, *, sfreq=None):
    if sfreq is None:
        # Exercise evidence without a trustworthy sampling grid.
        def no_rate():
            raise RuntimeError("sampling frequency unavailable")

        return SimpleNamespace(
            get_event_list=lambda: (events, event_id),
            get_runtime_detail=lambda name: hint
            if name == "data_interpretation_epoch_hint"
            else None,
            get_sfreq=no_rate,
        )
    data = _minimal_raw(Path("reviewed.fif"), sfreq=sfreq)
    data.set_event(events, event_id)
    if hint is not None:
        data.set_runtime_detail("data_interpretation_epoch_hint", hint)
    return data


def _bids_hint(stats, **fields):
    """Start with reviewed onsets. Counts must remain absent for missing evidence."""
    hint = {
        "source": "BIDS events.tsv",
        "placement_method": "interval",
        "time_field": "onset",
        "duration_field": "duration",
        "duration_stats": stats,
    }
    count = stats.get("numeric_count")
    if isinstance(count, int) and count > 0:
        hint.update(placement_event_count=count, unknown_duration_count=0)
    return {**hint, **fields}


def _single_interval(duration_stats, *, sfreq=250.0, **evidence):
    return _recording(
        np.array([[0, 0, 1]], dtype=np.int32),
        {"left": 1},
        _bids_hint(duration_stats, **evidence),
        sfreq=sfreq,
    )


def _ready_handoff(label_source="bids_events", placement="interval", **fields):
    return {
        "ready": True,
        "supervised_ready": True,
        "label_source": label_source,
        "placement_modes": [placement],
        "default_epoch_events": ["left"],
        "selected_event_names": ["left"],
        **fields,
    }


def _context(recordings, source="bids_events", placement="interval", **fields):
    return build_epoching_context(
        recordings, epoch_handoff=_ready_handoff(source, placement, **fields)
    )


@pytest.mark.parametrize(
    ("raw_mode", "expected"),
    [
        ("event_locked", EpochWindowMode.EVENT_LOCKED),
        ("duration", EpochWindowMode.DURATION),
    ],
)
def test_validated_epoch_window_mode_returns_typed_contract_value(
    raw_mode,
    expected,
):
    assert validated_epoch_window_mode(raw_mode) is expected


@pytest.mark.parametrize(
    "raw_mode",
    [None, "", " event_locked ", "fixed_duration", "EVENT_LOCKED", 1],
)
def test_validated_epoch_window_mode_rejects_unknown_or_coerced_values(raw_mode):
    with pytest.raises(ValueError, match="window_mode"):
        validated_epoch_window_mode(raw_mode)


@pytest.mark.parametrize(
    ("data", "expected_code"),
    [
        (
            _recording(np.array([[0, 0, 1]]), {"left": 1}, None),
            EpochContextAvailabilityCode.HINT_MISSING,
        ),
        (
            SimpleNamespace(
                get_event_list=lambda: (np.array([[0, 0, 1]]), {"left": 1}),
                get_runtime_detail=lambda _name: (_ for _ in ()).throw(
                    RuntimeError("runtime hint read failed")
                ),
                get_sfreq=lambda: 250.0,
            ),
            EpochContextAvailabilityCode.HINT_READ_FAILED,
        ),
    ],
    ids=["missing", "read-failed"],
)
def test_epoch_context_fails_closed_when_runtime_hint_is_unavailable(
    data,
    expected_code,
):
    context = _context([data], "internal_events", "internal_events")
    availability = validated_epoch_context_availability(context)

    assert availability.available is False
    assert availability.code is expected_code
    assert availability.window_mode is None
    assert "needs review" in availability.reason


@pytest.mark.parametrize(
    ("source", "placement", "expected_code"),
    [
        (
            "loaded_label_files",
            "interval",
            EpochContextAvailabilityCode.HANDOFF_SOURCE_MISMATCH,
        ),
        (
            "bids_events",
            "time_field",
            EpochContextAvailabilityCode.HANDOFF_PLACEMENT_MISMATCH,
        ),
    ],
)
def test_epoch_context_rejects_handoff_hint_semantic_mismatch(
    source, placement, expected_code
):
    data = _single_interval(
        {"numeric_count": 1, "min": 0.5, "max": 0.5}, class_map={"left": "left"}
    )
    availability = validated_epoch_context_availability(
        _context([data], source, placement)
    )
    assert availability.available is False
    assert availability.code is expected_code
    assert availability.window_mode is None


def test_epoch_context_rejects_ready_handoff_with_blockers():
    data = _recording(
        np.array([[0, 0, 1]]),
        {"left": 1},
        {
            "source": "Labels inside EEG files",
            "placement_method": "internal_events",
            "class_map": {"left": "left"},
        },
        sfreq=250.0,
    )
    context = _context(
        [data],
        "internal_events",
        "internal_events",
        supervised_blockers=["Event role mapping is incomplete."],
    )
    availability = validated_epoch_context_availability(context)
    assert availability.available is False
    assert availability.code is EpochContextAvailabilityCode.HANDOFF_UNAVAILABLE
    assert availability.reason == "Event role mapping is incomplete."


def test_epoch_context_rejects_multi_run_with_partial_bids_semantics():
    complete = _single_interval(
        {"row_count": 1, "numeric_count": 1, "min": 0.5, "max": 0.5},
        sfreq=250.0,
        placement_event_count=1,
        unknown_duration_count=0,
    )
    missing_duration_semantics = _recording(
        np.array([[250, 0, 1]]),
        {"left": 1},
        {
            "source": "BIDS events.tsv",
            "placement_method": "interval",
            "time_field": "onset",
        },
        sfreq=250.0,
    )

    availability = validated_epoch_context_availability(
        _context([complete, missing_duration_semantics])
    )
    assert availability.available is False
    assert availability.code is EpochContextAvailabilityCode.HINT_SEMANTICS_INVALID


@pytest.mark.parametrize(
    ("numeric", "low", "high", "placed", "unknown"),
    [
        (0, None, 0.5, 1, 0),
        (1, 1.0, 0.5, 1, 0),
        (1, None, 0.5, 1, 0),
        (1.5, 0.5, 0.5, 1, 0),
        (1, 0.5, 0.5, 1.5, 0),
        (1, 0.5, 0.5, 1, -0.5),
    ],
)
def test_inconsistent_bounds_and_fractional_counts_block_duration(
    numeric, low, high, placed, unknown
):
    data = _single_interval(
        {"numeric_count": numeric, "min": low, "max": high},
        placement_event_count=placed,
        unknown_duration_count=unknown,
    )
    availability = validated_epoch_context_availability(_context([data]))
    assert availability.available is False
    assert availability.code is EpochContextAvailabilityCode.DURATION_UNAVAILABLE


def test_bids_duration_errors_cannot_cancel_across_recordings():
    # Both runs claim two events. Their combined count hides both errors.
    recordings = [
        _single_interval(
            {"numeric_count": count, "min": 0.5, "max": 0.5},
            sfreq=250.0,
            placement_event_count=2,
            unknown_duration_count=0,
            class_map={"left": "left"},
        )
        for count in (1, 3)
    ]
    context = _context(recordings)
    availability = validated_epoch_context_availability(context)
    assert availability.code is EpochContextAvailabilityCode.DURATION_UNAVAILABLE
    assert context["recommended_events"] == []
    assert context["confirmation_requirement"] is None


def test_bids_partial_unknown_run_keeps_known_durations_and_per_run_aliases():
    known = {
        "min": 0.5,
        "max": 0.5,
        "numeric_count": 1,
        "row_count": 1,
        "value_counts": {"0.5": 1},
    }
    recordings = [
        _recording(
            np.array([[100, 0, 1]]),
            {name: 1},
            _bids_hint(
                stats,
                class_map={"1": name},
                placement_event_count=1,
                unknown_duration_count=int(not stats),
            ),
            sfreq=100.0,
        )
        for name, stats in (("right", {}), ("left", known))
    ]
    context = _context(recordings)
    assert context == _context(recordings[::-1])
    assert context["recommended_events"] == ["left", "right"]
    assert context["suggested_t_max"] == 0.49
    assert context["duration_stats"] == known
    assert context["confirmation_requirement"] is None


@pytest.mark.parametrize(
    ("duration", "sfreq"), [(None, 250.0), (0.5, 250.0), (12.0, 100.0)]
)
def test_external_interval_uses_exact_positive_duration_without_bids_confirmation(
    duration, sfreq
):
    hint = {
        "source": "Loaded label file",
        "placement_method": "interval",
        "duration_field": "duration",
        "duration_stats": {
            "numeric_count": int(duration is not None),
            "min": duration,
            "max": duration,
        },
    }
    if duration is None:
        hint["class_map"] = {"left": "left"}
    data = _recording(
        np.array([[0, 0, 1]], dtype=np.int32), {"left": 1}, hint, sfreq=sfreq
    )
    context = _context([data], "loaded_label_files")
    availability = validated_epoch_context_availability(context)
    assert context["confirmation_requirement"] is None
    if duration is None:
        assert availability.available is False
        assert availability.code is EpochContextAvailabilityCode.DURATION_UNAVAILABLE
        assert availability.window_mode is None
    else:
        assert availability.available
        assert context["suggested_t_max"] == duration


@pytest.mark.parametrize(
    ("sfreq", "duration", "expected_tmax"),
    [
        (100.0, 0.5, 0.49),
        (128.0, 0.5, 63 / 128),
        (250.0, 0.5, 124 / 250),
        (256.0, 1.25, 319 / 256),
        (100.0, 0.494, 0.49),
        (100.0, 0.501, 0.5),
    ],
)
def test_bids_interval_window_ends_at_last_sample_inside_half_open_duration(
    sfreq,
    duration,
    expected_tmax,
):
    data = _single_interval(
        {
            "numeric_count": 1,
            "min": duration,
            "max": duration,
        },
        sfreq=sfreq,
    )

    context = _context([data])

    assert context["suggested_t_max"] == pytest.approx(expected_tmax)


def test_bids_explicit_zero_duration_keeps_event_locked_default():
    duration_stats = {"numeric_count": 1, "min": 0.0, "max": 0.0}
    data = _single_interval(duration_stats, sfreq=250.0)

    context = _context([data])

    assert context["suggested_t_min"] == -0.2
    assert context["suggested_t_max"] == 1.0
    assert context["window_mode"] is EpochWindowMode.EVENT_LOCKED


def test_bids_missing_duration_evidence_is_unavailable():
    data = _single_interval({}, sfreq=250.0, time_field="onset")

    availability = validated_epoch_context_availability(_context([data]))

    assert availability.available is False
    assert availability.code is EpochContextAvailabilityCode.DURATION_UNAVAILABLE


def test_epoching_context_uses_interval_duration_for_default_window():
    data = _recording(
        np.array([[0, 0, 1], [250, 0, 2], [500, 0, 1]], dtype=np.int32),
        {"Left hand": 1, "Right hand": 2},
        _bids_hint(
            {"numeric_count": 3, "min": 0.5, "max": 1.25},
            label_field="trial_type",
            class_map={"left": "Left hand", "right": "Right hand"},
        ),
    )

    context = _context([data])

    assert context["source"] == "BIDS events.tsv"
    assert context["placement_label"] == "Label interval"
    assert context["recommended_events"] == ["Left hand", "Right hand"]
    assert context["suggested_t_min"] == 0.0
    assert context["suggested_t_max"] == 1.25
    assert context["suggested_baseline"] is None
    assert context["window_evidence"] == "Suggested from imported duration field."
    assert context["window_mode"] is EpochWindowMode.DURATION


def _two_event_bids_context(duration_stats, *, sfreq=None, **evidence):
    data = _recording(
        np.array([[0, 0, 1], [250, 0, 2]], dtype=np.int32),
        {"left": 1, "right": 2},
        _bids_hint(
            duration_stats, class_map={"left": "left", "right": "right"}, **evidence
        ),
        sfreq=sfreq,
    )
    return _context([data])


@pytest.mark.parametrize("stats", [{}, {"numeric_count": 0, "min": None, "max": None}])
def test_bids_reviewed_unknown_duration_uses_event_locked_default(stats):
    context = _two_event_bids_context(
        stats,
        label_field="trial_type",
        placement_event_count=2,
        unknown_duration_count=2,
    )

    assert context["suggested_t_min"] == -0.2
    assert context["suggested_t_max"] == 1.0
    assert context["suggested_baseline"] == (-0.2, 0.0)
    availability = validated_epoch_context_availability(context)
    assert availability.available
    assert availability.window_mode is EpochWindowMode.EVENT_LOCKED
    assert "reviewed BIDS event onset" in availability.window_explanation
    assert "missing" not in availability.window_explanation.casefold()
    assert "not usable" not in availability.window_explanation.casefold()
    evidence = context["window_evidence"]
    assert isinstance(evidence, str) and "durations are unknown" in evidence


def test_bids_epoching_context_flags_long_or_uneven_durations():
    context = _two_event_bids_context(
        {"numeric_count": 3, "min": 0.25, "max": 12.0}, label_field="trial_type"
    )

    assert context["suggested_t_min"] == 0.0
    assert context["suggested_t_max"] == 12.0
    assert context["window_mode"] == "duration"
    warning = context["window_warning"]
    assert isinstance(warning, str) and "review the EEG epoch window" in warning
    requirement = context["confirmation_requirement"]
    assert isinstance(requirement, dict)
    assert requirement["code"] == "bids_duration_review"
    assert requirement["message"] in warning
    assert requirement["scope"] == {
        "t_min": 0.0,
        "t_max": 12.0,
        "selected_events": ["left", "right"],
    }
    assert requirement["receipt"]


@pytest.mark.parametrize(
    "duration_stats",
    [
        {"numeric_count": 2, "min": 11.0, "max": 12.0},
        {"numeric_count": 2, "min": 0.25, "max": 1.0},
    ],
)
def test_bids_long_and_uneven_duration_policies_each_require_confirmation(
    duration_stats,
):
    context = _two_event_bids_context(duration_stats, sfreq=100.0)
    assert context["confirmation_requirement"] is not None


def test_bids_multi_run_epoch_hint_uses_all_runs_independent_of_file_order():
    def run(label, code, duration):
        name = f"{label.title()} hand"
        return _recording(
            np.array([[0, 0, code]], dtype=np.int32),
            {name: code},
            _bids_hint(
                {"numeric_count": 1, "min": duration, "max": duration},
                label_field="trial_type",
                class_map={label: name},
            ),
        )

    run_one = run("left", 1, 0.5)
    run_two = run("right", 2, 3.0)
    forward = _context([run_one, run_two])
    reversed_order = _context([run_two, run_one])

    assert forward == reversed_order
    assert forward["recommended_events"] == ["Left hand", "Right hand"]
    assert forward["suggested_t_min"] == 0.0
    assert forward["suggested_t_max"] == 3.0
    evidence = forward["window_evidence"]
    warning = forward["window_warning"]
    assert isinstance(evidence, str) and "all 2 selected runs" in evidence
    assert isinstance(warning, str) and "longest observed duration" in warning


@pytest.mark.parametrize(
    ("duration_stats", "unknown_count"),
    [
        ({"numeric_count": 1, "min": 0.5, "max": 0.5}, 0),
        ({"numeric_count": 1, "min": 0.0, "max": 0.0}, 0),
        ({"numeric_count": 0, "min": None, "max": None}, 1),
        ({}, 1),
    ],
)
def test_mixed_rates_require_resampling_regardless_of_bids_duration(
    duration_stats, unknown_count
):
    context = _context(
        [
            _single_interval(
                duration_stats,
                sfreq=rate,
                placement_event_count=1,
                unknown_duration_count=unknown_count,
            )
            for rate in (100.0, 256.0)
        ]
    )
    assert context["requires_common_sampling_frequency"] is True
    warning = context["window_warning"]
    assert isinstance(warning, str) and "Resample them to one shared rate" in warning
    availability = context["context_availability"]
    assert isinstance(availability, dict)
    assert availability["available"] is False
    assert availability["code"] == "sampling_frequency_mismatch"
    assert "different sampling frequencies (100 Hz, 256 Hz)" in availability["reason"]
    assert context["recommended_events"] == []
    if duration_stats.get("min") == 0.5:
        assert context["suggested_t_max"] == 0.5
        assert context["suggested_t_max_decimals"] == 2
    else:
        assert context["window_mode"] == "event_locked"


def test_epoching_context_maps_internal_class_codes_to_event_names():
    data = _recording(
        np.array([[0, 0, 769], [250, 0, 770], [500, 0, 768]], dtype=np.int32),
        {"769": 769, "770": 770, "768": 768},
        {
            "source": "Labels inside EEG files",
            "placement_method": "internal_events",
            "class_map": {"769": "Left hand", "770": "Right hand"},
        },
    )

    context = _context([data], "internal_events", "internal_events")

    assert context["placement_label"] == "Events inside EEG files"
    assert context["recommended_events"] == ["769", "770"]
    assert context["suggested_t_min"] == -0.2
    assert context["suggested_t_max"] == 1.0
    assert context["suggested_baseline"] == (-0.2, 0.0)


def test_event_names_survive_an_unavailable_event_count():
    data = SimpleNamespace(
        get_event_list=lambda: (None, {"left": 1}),
        get_runtime_detail=lambda _name: None,
        get_filename=lambda: "missing-events.fif",
    )

    context = build_epoching_context([data])

    assert context["source"] == "Manual EEG epoch setup"
    assert context["available_events"] == [{"name": "left", "count": None}]
