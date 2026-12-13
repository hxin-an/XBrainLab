"""Reviewed OpenNeuro P300 choices for selected BIDS recordings."""

P300_VALUE_CLASS_MAP = {
    "standard": "standard",
    "standard_with_reponse": "standard",
    "oddball": "oddball",
    "oddball_with_reponse": "oddball",
    "noise": "noise",
    "noise_with_reponse": "noise",
}


def p300_choices(subjects: tuple[str, ...], events: list[str]) -> dict[str, object]:
    value_decisions = {
        value: {
            "role": "stimulus",
            "keep_event": True,
            "use_as_class": True,
            "class_name": class_name,
        }
        for value, class_name in P300_VALUE_CLASS_MAP.items()
    }
    value_decisions.update(
        {
            "response": {
                "role": "response",
                "keep_event": False,
                "use_as_class": False,
            },
            "ignore": {
                "role": "system",
                "keep_event": False,
                "use_as_class": False,
            },
        }
    )
    return {
        "selected_bids_subjects": list(subjects),
        "label_carrier_choices": {
            path: {
                "label_field": "value",
                "anchor": "onset",
                "time_model": "seconds",
                "placement_method": "time_field",
                "value_decisions": value_decisions,
            }
            for path in events
        },
    }
