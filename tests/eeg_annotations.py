"""Read persisted EEG annotation semantics for import and label tests."""

import mne


def annotation_rows(
    annotations: mne.Annotations,
) -> list[tuple[float, float, str, tuple[str, ...]]]:
    return [
        (
            float(onset),
            float(duration),
            str(description),
            tuple(str(name) for name in annotations.ch_names[index]),
        )
        for index, (onset, duration, description) in enumerate(
            zip(
                annotations.onset,
                annotations.duration,
                annotations.description,
                strict=True,
            )
        )
    ]
