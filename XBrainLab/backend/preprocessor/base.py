"""Base class for all EEG preprocessors."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from typing import Any

from XBrainLab.backend.dataset.recording import Raw

from ..application.owned_work import (
    bind_captured_owned_work,
    capture_owned_work,
    owned_work_checkpoint,
)
from ..utils import validate_list_type


def checked_recordings(recordings: list[Raw], stage: str) -> Iterator[Raw]:
    """Check cancellation before work and report only completed recordings."""
    total = len(recordings)
    for index, recording in enumerate(recordings):
        owned_work_checkpoint(stage, completed=index, total=total)
        yield recording
        owned_work_checkpoint(stage, completed=index + 1, total=total)


class PreprocessBase:
    """Base class for preprocessors.

    Provides the common interface for all preprocessing operations. Subclasses
    must implement :meth:`_data_preprocess` and :meth:`get_preprocess_desc`.

    Attributes:
        preprocessed_data_list: List of :class:`~XBrainLab.backend.load_data.Raw`
            instances to be preprocessed.

    """

    max_parallel_recordings = 1

    def __init__(
        self, preprocessed_data_list: list[Raw], *, _reuse_detached: bool = False
    ):
        """Detach fresh inputs and preserve aliases across the working batch.

        Args:
            preprocessed_data_list: List of
                :class:`~XBrainLab.backend.load_data.Raw` instances to
                preprocess.
            _reuse_detached: Only for later steps of one unpublished recipe.

        Raises:
            TypeError: If the list contains invalid types.
            ValueError: If the list is empty.

        """
        recordings = list(preprocessed_data_list)
        if not recordings:
            raise ValueError("No valid data is loaded")
        validate_list_type(recordings, Raw, "preprocessed_data_list")
        if not _reuse_detached:
            memo: dict[int, Any] = {}
            recordings = [
                deepcopy(recording, memo)
                for recording in checked_recordings(
                    recordings, "Preparing working EEG recordings"
                )
            ]
        self.preprocessed_data_list = recordings

    def get_preprocessed_data_list(self) -> list[Raw]:
        """Get the preprocessed data list."""
        return self.preprocessed_data_list

    def get_preprocess_desc(self, *args, **kwargs) -> str:
        """Returns a human-readable description of the preprocessing step.

        Args:
            *args: Preprocessing-specific positional arguments.
            **kwargs: Preprocessing-specific keyword arguments.

        Returns:
            A string describing the preprocessing operation.

        Raises:
            NotImplementedError: Must be overridden by subclasses.

        """
        raise NotImplementedError

    def data_preprocess(self, *args, **kwargs) -> list[Raw]:
        """Applies preprocessing to all data in the list.

        Iterates over each item in ``preprocessed_data_list``, calls
        :meth:`_data_preprocess`, and records the operation description
        in each item's preprocessing history.

        Args:
            *args: Preprocessing-specific positional arguments forwarded to
                :meth:`_data_preprocess`.
            **kwargs: Preprocessing-specific keyword arguments forwarded to
                :meth:`_data_preprocess`.

        Returns:
            The list of preprocessed
            :class:`~XBrainLab.backend.load_data.Raw` instances.

        """
        if (
            len(self.preprocessed_data_list) <= 1
            or self.max_parallel_recordings == 1
            or not self._has_distinct_mne_instances()
        ):
            for recording in checked_recordings(
                self.preprocessed_data_list, "Preprocessing EEG recordings"
            ):
                self._process_recording(recording, *args, **kwargs)
            return self.preprocessed_data_list
        return self._data_preprocess_parallel(*args, **kwargs)

    def _process_recording(self, recording: Raw, *args, **kwargs) -> None:
        self._data_preprocess(recording, *args, **kwargs)
        recording.add_preprocess(self.get_preprocess_desc(*args, **kwargs))

    def _data_preprocess_parallel(self, *args, **kwargs) -> list[Raw]:
        """Run independent recording transforms with bounded worker ownership."""
        total = len(self.preprocessed_data_list)
        worker_count = min(2, self.max_parallel_recordings)
        captured_work = capture_owned_work()
        completed = 0

        def process_one(preprocessed_data: Raw) -> None:
            with bind_captured_owned_work(captured_work):
                owned_work_checkpoint(
                    "Preprocessing EEG recordings",
                    completed=completed,
                    total=total,
                )
                self._process_recording(preprocessed_data, *args, **kwargs)

        with ThreadPoolExecutor(
            max_workers=worker_count,
            thread_name_prefix="XBrainLab-preprocess-recording",
        ) as executor:
            # Submit only one bounded batch. Executor shutdown drains admitted
            # workers before propagating a transform failure or cancellation.
            for start in range(0, total, worker_count):
                batch = self.preprocessed_data_list[start : start + worker_count]
                futures = [executor.submit(process_one, row) for row in batch]
                for future in futures:
                    future.result()
                completed += len(batch)
                owned_work_checkpoint(
                    "Preprocessing EEG recordings",
                    completed=completed,
                    total=total,
                )
        return self.preprocessed_data_list

    def _has_distinct_mne_instances(self) -> bool:
        """Reject a duplicate source retained by the deepcopy memo."""
        return len({id(row.get_mne()) for row in self.preprocessed_data_list}) == len(
            self.preprocessed_data_list
        )

    def _data_preprocess(self, preprocessed_data: Raw, *args, **kwargs) -> None:
        """Applies a single preprocessing step to one data instance.

        Args:
            preprocessed_data: The data instance to preprocess.
            *args: Preprocessing-specific positional arguments.
            **kwargs: Preprocessing-specific keyword arguments.

        Raises:
            NotImplementedError: Must be overridden by subclasses.

        """
        raise NotImplementedError
