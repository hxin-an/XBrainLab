"""Event requirements shared by the two EEG epoching operations."""

from ..application.owned_work import owned_work_checkpoint
from ..dataset.recording import Raw


def validate_epoch_events(recordings: list[Raw], *, windowed: bool) -> None:
    """Inspect detached recordings because event detection can populate their cache."""
    message = (
        "Validating sliding-window EEG recordings"
        if windowed
        else "Validating EEG epoch recordings"
    )
    for index, recording in enumerate(recordings):
        owned_work_checkpoint(message, completed=index, total=len(recordings))
        if not recording.is_raw():
            raise ValueError("Only raw data can be epoched, got epochs")
        events, event_ids = recording.get_event_list()
        if not event_ids:
            raise ValueError(f"No event markers found for {recording.get_filename()}")
        if windowed and (len(events) != 1 or len(event_ids) != 1):
            raise ValueError(
                "Should only contain single event label, "
                f"found events={len(events)}, event_id={len(event_ids)}"
            )
        owned_work_checkpoint(message, completed=index + 1, total=len(recordings))
