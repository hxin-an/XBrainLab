"""Command objects for the backend application service."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, ClassVar

from XBrainLab.backend.training.input_contract import DEFAULT_TRAINING_OUTPUT_DIR
from XBrainLab.backend.training.state import TrainingRunIdentity

if TYPE_CHECKING:
    from .dataset_split_preview import DatasetSplitPreviewReceipt
    from .evaluation_render import EvaluationSummaryIdentity


class CommandName(str, Enum):
    """Names understood by :class:`ApplicationService`."""

    SCAN_SOURCE = "scan_source"
    REVIEW_INTERPRETATION = "review_interpretation"
    PREVIEW_INTERPRETATION = "preview_interpretation"
    VALIDATE_INTERPRETATION = "validate_interpretation"
    APPLY_INTERPRETATION = "apply_interpretation"
    SAVE_INTERPRETATION_RECIPE = "save_interpretation_recipe"
    RELOAD_INTERPRETATION_RECIPE = "reload_interpretation_recipe"
    UPDATE_METADATA = "update_metadata"
    APPLY_SMART_PARSE = "apply_smart_parse"
    REMOVE_FILES = "remove_files"
    PREPROCESS = "preprocess"
    CREATE_EPOCH = "create_epoch"
    CONFIGURE_DATASET_SPLIT = "configure_dataset_split"
    CLEAR_DATASETS = "clear_datasets"
    CONFIGURE_TRAINING = "configure_training"
    TRAIN = "train"
    DISCARD_TRAINING_PREPARATION = "discard_training_preparation"
    STOP_TRAINING = "stop_training"
    CLEAR_TRAINING_HISTORY = "clear_training_history"
    EVALUATE = "evaluate"
    VISUALIZE = "visualize"
    SALIENCY = "saliency"
    APPLY_MONTAGE = "apply_montage"
    QUERY_STATE = "query_state"
    RESET_PREPROCESS = "reset_preprocess"
    RESET_SESSION = "reset_session"
    NEW_SESSION = "new_session"


class PreprocessOperation(str, Enum):
    """Supported preprocessing operations."""

    BANDPASS = "bandpass"
    NOTCH = "notch"
    RESAMPLE = "resample"
    NORMALIZE = "normalize"
    REREFERENCE = "rereference"
    SELECT_CHANNELS = "select_channels"
    CHANNEL_SELECTION = "channel_selection"
    SET_MONTAGE = "set_montage"
    STANDARD = "standard"


class _NamedCommand:
    """Keep routing read-only and outside the serialized command arguments."""

    _name: ClassVar[CommandName]

    @property
    def name(self) -> CommandName:
        return type(self)._name


@dataclass(frozen=True)
class ScanSourceCommand(_NamedCommand):
    """Scan a source path for EEG files, label carriers, and metadata."""

    source_path: str
    source_hint: str = "auto"
    label_sources: list[str] = field(default_factory=list)
    selected_bids_subjects: list[str] = field(default_factory=list)
    catalog_only: bool = False

    _name = CommandName.SCAN_SOURCE


@dataclass(frozen=True)
class PreviewInterpretationCommand(_NamedCommand):
    """Build and preview a candidate data interpretation."""

    scan_id: str | None = None
    choices: dict[str, Any] = field(default_factory=dict)
    resource_preflight_confirmed: bool = False
    resource_preflight_token: str | None = None

    _name = CommandName.PREVIEW_INTERPRETATION


@dataclass(frozen=True)
class ReviewInterpretationCommand(_NamedCommand):
    """Scan, preview, and validate a Data Interpretation candidate."""

    source_path: str
    source_hint: str = "auto"
    label_sources: list[str] = field(default_factory=list)
    choices: dict[str, Any] = field(default_factory=dict)
    resource_preflight_confirmed: bool = False
    resource_preflight_token: str | None = None

    _name = CommandName.REVIEW_INTERPRETATION


@dataclass(frozen=True)
class ValidateInterpretationCommand(_NamedCommand):
    """Validate an interpretation candidate."""

    candidate_id: str | None = None

    _name = CommandName.VALIDATE_INTERPRETATION


@dataclass(frozen=True)
class ApplyInterpretationCommand(_NamedCommand):
    """Apply a validated interpretation to the active backend session."""

    candidate_id: str | None = None
    confirmed: bool = False
    resource_preflight_confirmed: bool = False
    resource_preflight_token: str | None = None

    _name = CommandName.APPLY_INTERPRETATION


@dataclass(frozen=True)
class SaveInterpretationRecipeCommand(_NamedCommand):
    """Save the applied interpretation as a replayable recipe."""

    recipe_path: str | None = None

    _name = CommandName.SAVE_INTERPRETATION_RECIPE


@dataclass(frozen=True)
class ReloadInterpretationRecipeCommand(_NamedCommand):
    """Reload a recipe and re-run scan/preview/validation without applying."""

    recipe_path: str
    resource_preflight_confirmed: bool = False
    resource_preflight_token: str | None = None

    _name = CommandName.RELOAD_INTERPRETATION_RECIPE


@dataclass(frozen=True)
class LabelImportPlan:
    """Plan for loading label paths and applying them to selected raw data."""

    preview_id: str | None = None
    target_indices: list[int] = field(default_factory=list)
    label_paths: list[str] = field(default_factory=list)
    label_configs: dict[str, dict[str, Any]] = field(default_factory=dict)
    mapping: Any = None
    file_mapping: dict[str, str] = field(default_factory=dict)
    mode: str = "batch"
    selected_event_names: list[str] | set[str] | None = None


@dataclass(frozen=True)
class MetadataUpdate:
    """Metadata edit for one loaded file."""

    index: int
    subject: str | None = None
    session: str | None = None


@dataclass(frozen=True)
class UpdateMetadataCommand(_NamedCommand):
    """Update subject/session metadata for one or more loaded files."""

    index: int | None = None
    subject: str | None = None
    session: str | None = None
    updates: list[MetadataUpdate] = field(default_factory=list)

    _name = CommandName.UPDATE_METADATA


@dataclass(frozen=True)
class ApplySmartParseCommand(_NamedCommand):
    """Apply filename parser results to loaded-file metadata."""

    results: dict[str, tuple[str, str] | list[str] | Any]

    _name = CommandName.APPLY_SMART_PARSE


@dataclass(frozen=True)
class RemoveFilesCommand(_NamedCommand):
    """Remove loaded raw files by row/index."""

    indices: list[int]

    _name = CommandName.REMOVE_FILES


TableEdit = UpdateMetadataCommand | ApplySmartParseCommand | RemoveFilesCommand


@dataclass(frozen=True)
class PreprocessCommand(_NamedCommand):
    """Apply a preprocessing operation to the active study."""

    operation: PreprocessOperation | str
    low_freq: float | None = None
    high_freq: float | None = None
    notch_freq: float | None = None
    rate: float | None = None
    method: str | None = None
    channels: list[str] | None = None
    montage_name: str | None = None

    _name = CommandName.PREPROCESS


@dataclass(frozen=True)
class CreateEpochCommand(_NamedCommand):
    """Create epochs from preprocessed data."""

    t_min: float
    t_max: float
    baseline: list[float] | tuple[float | None, float | None] | None = None
    event_ids: list[str] | dict[str, int] | None = None
    confirmation_receipt: str | None = None

    _name = CommandName.CREATE_EPOCH


@dataclass(frozen=True)
class SaveDatasetSplitCommand(_NamedCommand):
    """Save a validated train/validation/test split specification."""

    test_ratio: float = 0.2
    val_ratio: float = 0.2
    split_strategy: str = "trial"
    training_mode: str = "group"
    split_config: dict[str, Any] | None = None
    preview_receipt: DatasetSplitPreviewReceipt | None = None

    _name = CommandName.CONFIGURE_DATASET_SPLIT


@dataclass(frozen=True)
class ClearDatasetsCommand(_NamedCommand):
    """Clear generated datasets and any training plan tied to them."""

    confirmed: bool = False

    _name = CommandName.CLEAR_DATASETS


@dataclass(frozen=True)
class ConfigureTrainingCommand(_NamedCommand):
    """Configure model and training hyperparameters."""

    epoch: int | None = None
    batch_size: int | None = None
    learning_rate: float | None = None
    repeat: int = 1
    seed: int | None = None
    device: str = "auto"
    optimizer: str = "adam"
    optimizer_params: dict[str, Any] = field(default_factory=dict)
    save_checkpoints_every: int = 0
    output_dir: str = DEFAULT_TRAINING_OUTPUT_DIR
    evaluation_option: str | None = None
    model_name: str | None = None
    model_params: dict[str, Any] = field(default_factory=dict)
    pretrained_weight_path: str | None = None
    class_weight_mode: str = "off"
    custom_class_weights: dict[str, float] = field(default_factory=dict)
    early_stopping_enabled: bool = False
    early_stopping_patience: int = 3
    early_stopping_min_delta: float = 0.0

    _name = CommandName.CONFIGURE_TRAINING


@dataclass(frozen=True)
class TrainCommand(_NamedCommand):
    """Start model training."""

    append: bool = True
    interactive: bool = True
    confirmed: bool = False
    resource_preflight_confirmed: bool = False
    resource_preflight_token: str | None = None

    _name = CommandName.TRAIN


@dataclass(frozen=True)
class DiscardTrainingPreparationCommand(_NamedCommand):
    """Discard one pending resource receipt and speculative split candidate."""

    resource_preflight_token: str | None = None

    _name = CommandName.DISCARD_TRAINING_PREPARATION


@dataclass(frozen=True)
class StopTrainingCommand(_NamedCommand):
    """Stop an active training run."""

    wait_timeout: float | None = None
    expected_run: TrainingRunIdentity | None = None

    def __post_init__(self) -> None:
        if self.expected_run is not None and not isinstance(
            self.expected_run, TrainingRunIdentity
        ):
            raise TypeError("Expected training run must use the typed identity.")

    _name = CommandName.STOP_TRAINING


@dataclass(frozen=True)
class ClearTrainingHistoryCommand(_NamedCommand):
    """Clear training plan/run history while preserving current configuration."""

    confirmed: bool = False

    _name = CommandName.CLEAR_TRAINING_HISTORY


@dataclass(frozen=True)
class EvaluateCommand(_NamedCommand):
    """Read a detached summary of available Evaluation plans and runs."""

    target: str | None = None
    summary_identity: EvaluationSummaryIdentity | None = None

    _name = CommandName.EVALUATE


@dataclass(frozen=True)
class VisualizeCommand(_NamedCommand):
    """Read visualization readiness and available view summaries."""

    view: str | None = None

    _name = CommandName.VISUALIZE


@dataclass(frozen=True)
class SaliencyCommand(_NamedCommand):
    """Configure or query saliency readiness."""

    method: str | None = None
    params: dict[str, Any] | None = None
    resource_preflight_confirmed: bool = False
    resource_preflight_token: str | None = None

    _name = CommandName.SALIENCY


@dataclass(frozen=True)
class ApplyMontageCommand(_NamedCommand):
    """Apply confirmed channel-to-electrode positions without changing identity."""

    channels: list[str] = field(default_factory=list)
    positions: list[tuple[float, float, float]] = field(default_factory=list)
    montage_name: str | None = None
    electrode_names: list[str] | None = None
    restore_bids: bool = False
    keep_bids_layout: bool | None = None

    _name = CommandName.APPLY_MONTAGE


@dataclass(frozen=True)
class QueryStateCommand(_NamedCommand):
    """Read-only typed query through the application service."""

    query: str = "state"
    params: dict[str, Any] = field(default_factory=dict)

    _name = CommandName.QUERY_STATE


@dataclass(frozen=True)
class ResetPreprocessCommand(_NamedCommand):
    """Reset preprocessing to loaded raw data and remove downstream artifacts."""

    confirmed: bool = False

    _name = CommandName.RESET_PREPROCESS


@dataclass(frozen=True)
class ResetSessionCommand(_NamedCommand):
    """Clear loaded data and downstream state."""

    confirmed: bool = False

    _name = CommandName.RESET_SESSION


@dataclass(frozen=True)
class NewSessionCommand(_NamedCommand):
    """Start a new single-backend session by clearing current state."""

    confirmed: bool = False

    _name = CommandName.NEW_SESSION


Command = (
    ScanSourceCommand
    | ReviewInterpretationCommand
    | PreviewInterpretationCommand
    | ValidateInterpretationCommand
    | ApplyInterpretationCommand
    | SaveInterpretationRecipeCommand
    | ReloadInterpretationRecipeCommand
    | UpdateMetadataCommand
    | ApplySmartParseCommand
    | RemoveFilesCommand
    | PreprocessCommand
    | CreateEpochCommand
    | SaveDatasetSplitCommand
    | ClearDatasetsCommand
    | ConfigureTrainingCommand
    | TrainCommand
    | DiscardTrainingPreparationCommand
    | StopTrainingCommand
    | ClearTrainingHistoryCommand
    | EvaluateCommand
    | VisualizeCommand
    | SaliencyCommand
    | ApplyMontageCommand
    | QueryStateCommand
    | ResetPreprocessCommand
    | ResetSessionCommand
    | NewSessionCommand
)


def command_name(command: Command | Any) -> CommandName:
    """Return the routing name for a command-like object."""
    name = getattr(command, "name", None)
    if isinstance(name, CommandName):
        return name
    if isinstance(name, str):
        return CommandName(name)
    raise TypeError(f"Unsupported command object: {command!r}")
