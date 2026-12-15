"""Data loader module for validating and applying loaded raw EEG data to a study."""

from typing import TYPE_CHECKING

from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.exceptions import DataMismatchError

from ..utils import validate_list_type, validate_type

if TYPE_CHECKING:  # pragma: no cover
    from ..study import Study


class RawDataLoader(list):
    """Container and validator for a collection of loaded raw data files.

    Extends ``list`` to store ``Raw`` objects while enforcing consistency
    checks (channel identity, data type, and epoch shape) across loaded files.
    Raw recordings may retain different sample frequencies until the explicit
    resampling step; epoched inputs must already share one frequency.

    Args:
        raw_data_list: Initial list of loaded raw data objects.

    Raises:
        ValueError: If the initial data list is inconsistent.

    """

    def __init__(self, raw_data_list: list[Raw] | None = None):
        if raw_data_list is None:
            raw_data_list = []
        validate_list_type(raw_data_list, Raw, "raw_data_list")
        super().__init__(raw_data_list)
        if raw_data_list:
            self.validate()

    def validate(self) -> None:
        """Validate the loaded raw data consistency.

        Raises:
            ValueError: If the loaded raw data is inconsistent or empty.

        """
        if not self:
            raise ValueError("No dataset has been loaded")
        validate_type(self[0], Raw, "raw")
        for index in range(1, len(self)):
            self.check_loaded_data_consistency(self[index], idx=0)

    def check_loaded_data_consistency(self, raw: Raw, idx: int = -1) -> None:
        """Require the same channel layout and, after epoching, sampling grid."""
        validate_type(raw, Raw, "raw")
        if not self:
            return
        reference = self[idx]

        def require_equal(field: str, expected: object, actual: object) -> None:
            if expected != actual:
                raise DataMismatchError(
                    f"{field} inconsistent: "
                    f"expected {expected} from {reference.get_filename()}, "
                    f"got {actual} from {raw.get_filename()}."
                )

        require_equal("Dataset channel numbers", reference.get_nchan(), raw.get_nchan())
        first, other = reference.get_mne(), raw.get_mne()
        require_equal("Dataset channel names or order", first.ch_names, other.ch_names)
        require_equal(
            "Dataset channel types",
            first.get_channel_types(),
            other.get_channel_types(),
        )
        require_equal(
            "Dataset type",
            "raw" if reference.is_raw() else "epochs",
            "raw" if raw.is_raw() else "epochs",
        )
        if not raw.is_raw():
            require_equal(
                "Dataset sample frequency", reference.get_sfreq(), raw.get_sfreq()
            )
            require_equal(
                "Epoch duration",
                reference.get_epoch_duration(),
                raw.get_epoch_duration(),
            )

    def append(self, raw: Raw) -> None:
        """Append the loaded raw data to the dataset.

        Args:
            raw: Loaded raw data.

        """
        self.check_loaded_data_consistency(raw)
        super().append(raw)

    def apply(self, study: "Study", force_update: bool = False) -> None:
        """Apply the loaded raw data to the study.

        Args:
            study: XBrainLab Study to apply the loaded raw data.
            force_update: Whether to force override and clear the data of
                following steps.

        """
        from ..study import Study

        validate_type(study, Study, "study")
        self.validate()
        study.set_loaded_data_list(list(self), force_update=force_update)
