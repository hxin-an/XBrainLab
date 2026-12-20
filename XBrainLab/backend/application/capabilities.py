"""Command capability policy for the backend application service."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from typing import Any

from XBrainLab.backend.model_requirements import minimum_samples_for_model
from XBrainLab.backend.supervised_readiness import (
    MINIMUM_SUPERVISED_CLASS_COUNT,
    insufficient_usable_classes_message,
)

from .commands import CommandName
from .epoch_handoff_blockers import (
    EpochHandoffBlockerCode,
    decode_epoch_handoff_blocker_codes,
)
from .state import ApplicationStateSnapshot, EpochStateSnapshot

RECOVERY_COMMAND_NAMES = frozenset(
    {
        CommandName.STOP_TRAINING.value,
        CommandName.RESET_SESSION.value,
        CommandName.NEW_SESSION.value,
    }
)
UNRELIABLE_STATE_ALLOWED_COMMAND_NAMES = frozenset(
    {CommandName.QUERY_STATE.value, *RECOVERY_COMMAND_NAMES}
)
SALIENCY_TRAINING_ACTIVE_REASON = (
    "Wait for training to finish before configuring saliency."
)
READ_COMMANDS = frozenset(
    {CommandName.QUERY_STATE, CommandName.EVALUATE, CommandName.VISUALIZE}
)
_TRAINING_BLOCKERS = {
    CommandName.TRAIN: "Training is already running.",
    CommandName.CONFIGURE_TRAINING: (
        "Stop training before changing training configuration."
    ),
    CommandName.CONFIGURE_DATASET_SPLIT: (
        "Stop training before changing data splitting."
    ),
    CommandName.CLEAR_DATASETS: "Stop training before clearing generated datasets.",
    CommandName.DISCARD_TRAINING_PREPARATION: (
        "Stop training before discarding training preparation."
    ),
    CommandName.CLEAR_TRAINING_HISTORY: "Stop training before clearing history.",
    CommandName.RESET_PREPROCESS: "Stop training before resetting preprocessing.",
    CommandName.SALIENCY: SALIENCY_TRAINING_ACTIVE_REASON,
}
_MISSING_IMPORT_DEFAULT_BLOCKER_CODES = frozenset(
    {
        EpochHandoffBlockerCode.MISSING_CLASS_LABELS,
        EpochHandoffBlockerCode.MISSING_REVIEWED_TARGET,
    }
)


@dataclass(frozen=True)
class CommandCapability:
    """Whether a command can currently be executed and why."""

    command_name: str
    enabled: bool
    reasons: list[str] = field(default_factory=list)
    long_running: bool = False
    destructive: bool = False
    confirmation_required: bool = False
    can_auto_execute: bool = True
    requires_confirmation: bool = False
    decision_boundary: str | None = None
    continue_allowed_after_success: bool = True
    retry_limit: int = 2
    stop_after_success: bool = False
    blocks_downstream_until_confirmed: bool = False

    def __post_init__(self) -> None:
        # Both public spellings describe the same approval, including older callers.
        if self.requires_confirmation != self.confirmation_required:
            object.__setattr__(self, "requires_confirmation", True)
            object.__setattr__(self, "confirmation_required", True)

    @property
    def command(self) -> str:
        return self.command_name

    @property
    def available(self) -> bool:
        return self.enabled

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CapabilityPolicy:
    """Collection of capabilities keyed by command name."""

    capabilities: dict[str, CommandCapability]

    def get(self, command_name: CommandName | str) -> CommandCapability:
        key = (
            command_name.value
            if isinstance(command_name, CommandName)
            else command_name
        )
        return self.capabilities[key]

    def to_dict(self) -> dict[str, Any]:
        return {
            name: capability.to_dict() for name, capability in self.capabilities.items()
        }


def active_work_blocker(
    name: CommandName, state: ApplicationStateSnapshot, *, saliency_busy: bool = False
) -> str | None:
    """A background job keeps its inputs until completion, including after Stop."""
    if name in READ_COMMANDS or name is CommandName.STOP_TRAINING:
        return None
    if state.active_training.is_running:
        return _TRAINING_BLOCKERS.get(name, "Stop training before changing the study.")
    if saliency_busy or state.visualization.post_training_saliency.phase.active:
        return "Saliency computation is already running. Wait for it to finish."
    return None


def saliency_configuration_reasons(
    state: ApplicationStateSnapshot, *, saliency_busy: bool = False
) -> list[str]:
    """Explain configuration independently of access to the read-only summary."""
    reasons = []
    if blocker := active_work_blocker(
        CommandName.SALIENCY, state, saliency_busy=saliency_busy
    ):
        reasons.append(blocker)
    training = state.active_training
    if not (
        training.has_trainer or (training.has_model and training.has_training_option)
    ):
        reasons.append(
            "Select a model and training settings before configuring saliency."
        )
    return reasons


_FIXED_BOUNDARIES = {
    CommandName.SCAN_SOURCE: "read_only_discovery",
    CommandName.REVIEW_INTERPRETATION: "semantic_review",
    CommandName.PREVIEW_INTERPRETATION: "semantic_preview",
    CommandName.VALIDATE_INTERPRETATION: "semantic_validation",
    CommandName.SAVE_INTERPRETATION_RECIPE: "write_recipe",
    CommandName.RELOAD_INTERPRETATION_RECIPE: "recipe_reload_preview",
    CommandName.TRAIN: "long_running",
}
_DESTRUCTIVE = {
    CommandName.CLEAR_DATASETS: "destructive_dataset_cleanup",
    CommandName.CLEAR_TRAINING_HISTORY: "destructive_training_history_cleanup",
    CommandName.RESET_PREPROCESS: "destructive_preprocess_reset",
    CommandName.RESET_SESSION: "destructive_session_reset",
    CommandName.NEW_SESSION: "destructive_new_session",
}
_TURN_ENDING = frozenset(
    {
        CommandName.APPLY_INTERPRETATION,
        CommandName.TRAIN,
        CommandName.STOP_TRAINING,
    }
)


def build_capability_policy(state: ApplicationStateSnapshot) -> CapabilityPolicy:
    """Build all command capabilities from the same snapshot in contract order."""
    blockers = _command_blockers(state)
    policy = CapabilityPolicy(
        {name.value: _capability(state, name, blockers[name]) for name in CommandName}
    )
    if state.state_reliable:
        return policy
    return fail_closed_capability_policy(
        policy, _unreliable_state_reason(state.read_errors)
    )


def _requires_reset_confirmation(
    state: ApplicationStateSnapshot, name: CommandName
) -> bool:
    dataset = state.active_dataset
    training = state.active_training
    downstream = dataset.has_epoch_data or dataset.has_datasets or training.has_trainer
    if name is CommandName.RESET_PREPROCESS:
        return downstream or bool(state.preprocessed.operations)
    return (
        downstream
        or dataset.has_raw_data
        or dataset.has_preprocessed_data
        or training.has_model
        or training.has_training_option
    )


def _capability(
    state: ApplicationStateSnapshot, name: CommandName, reasons: list[str]
) -> CommandCapability:
    """Confirmation describes the change itself, before temporary work blockers."""
    boundary = _FIXED_BOUNDARIES.get(name)
    confirm = name is CommandName.TRAIN
    destructive = name in _DESTRUCTIVE
    if name is CommandName.APPLY_INTERPRETATION:
        confirm = (
            state.interpretation.pending_confirmation
            or state.active_dataset.has_raw_data
        )
        boundary = "semantic_apply" if confirm else "data_apply"
    elif destructive:
        confirm = not reasons and (
            name in (CommandName.CLEAR_DATASETS, CommandName.CLEAR_TRAINING_HISTORY)
            or _requires_reset_confirmation(state, name)
        )
        boundary = _DESTRUCTIVE[name] if confirm else None

    if blocker := active_work_blocker(name, state):
        reasons = [blocker, *reasons]
    terminal = name in _TURN_ENDING
    return CommandCapability(
        command_name=name.value,
        enabled=not reasons,
        reasons=reasons,
        long_running=name is CommandName.TRAIN,
        destructive=destructive,
        can_auto_execute=not confirm and name is not CommandName.STOP_TRAINING,
        requires_confirmation=confirm,
        decision_boundary=boundary,
        continue_allowed_after_success=not terminal,
        retry_limit=0 if terminal else 2,
        stop_after_success=terminal or name is CommandName.EVALUATE,
        blocks_downstream_until_confirmed=name is CommandName.APPLY_INTERPRETATION
        and confirm,
    )


def _command_blockers(state: ApplicationStateSnapshot) -> dict[CommandName, list[str]]:
    dataset = state.active_dataset
    training = state.active_training
    interpretation = state.interpretation
    edit = _raw_edit_blockers(state)
    labels = _supervised_label_blockers(state)
    downstream = dataset.has_epoch_data or dataset.has_datasets

    def raw(message: str) -> list[str]:
        return [] if dataset.has_raw_data else [message]

    preprocess = raw("Load raw data before preprocessing.")
    epoch = raw("Load raw data before creating EEG epochs.")
    if downstream:
        preprocess.append(
            "Reset the session before changing preprocessing after EEG epochs "
            "are created or dataset generation."
        )
        epoch.append(
            "Reset the session before recreating EEG epochs for the active dataset."
        )

    return {
        CommandName.SCAN_SOURCE: [],
        CommandName.REVIEW_INTERPRETATION: [],
        CommandName.PREVIEW_INTERPRETATION: []
        if interpretation.has_scan_result
        else ["Scan a data source before previewing interpretation."],
        CommandName.VALIDATE_INTERPRETATION: []
        if interpretation.has_candidate
        else ["Preview an interpretation candidate before validation."],
        CommandName.APPLY_INTERPRETATION: _interpretation_apply_blockers(state, edit),
        CommandName.SAVE_INTERPRETATION_RECIPE: []
        if interpretation.has_applied_interpretation
        else ["Apply an interpretation before saving a recipe."],
        CommandName.RELOAD_INTERPRETATION_RECIPE: [],
        CommandName.UPDATE_METADATA: raw("Load raw data before updating metadata.")
        + edit,
        CommandName.APPLY_SMART_PARSE: raw("Load raw data before applying smart parse.")
        + edit,
        CommandName.REMOVE_FILES: raw("Load raw data before removing files.") + edit,
        CommandName.PREPROCESS: preprocess,
        CommandName.CREATE_EPOCH: epoch + _epoch_context_blockers(state),
        CommandName.CONFIGURE_DATASET_SPLIT: _split_blockers(state, labels),
        CommandName.CLEAR_DATASETS: _clear_dataset_blockers(state),
        CommandName.CONFIGURE_TRAINING: [],
        CommandName.TRAIN: _training_blockers(state, labels),
        CommandName.DISCARD_TRAINING_PREPARATION: []
        if dataset.has_saved_split
        else ["No saved data splitting specification is being prepared."],
        CommandName.STOP_TRAINING: []
        if training.is_running
        else ["No training run is active."],
        CommandName.CLEAR_TRAINING_HISTORY: []
        if training.has_trainer and state.evaluation.total_plans != 0
        else ["No training history is available to clear."],
        CommandName.EVALUATE: _evaluation_blockers(state),
        CommandName.VISUALIZE: _visualization_blockers(state),
        CommandName.SALIENCY: _saliency_blockers(state),
        CommandName.APPLY_MONTAGE: raw(
            "Load EEG data before configuring electrode layout."
        ),
        CommandName.QUERY_STATE: [],
        CommandName.RESET_PREPROCESS: raw(
            "Load raw data before resetting preprocessing."
        ),
        CommandName.RESET_SESSION: [],
        CommandName.NEW_SESSION: [],
    }


def fail_closed_capability_policy(
    policy: CapabilityPolicy,
    reason: str,
) -> CapabilityPolicy:
    """Disable uncertain actions while preserving conservative recovery commands."""
    capabilities: dict[str, CommandCapability] = {}
    destructive_recovery = {
        CommandName.RESET_SESSION.value,
        CommandName.NEW_SESSION.value,
    }
    for name, capability in policy.capabilities.items():
        if name in destructive_recovery:
            capabilities[name] = replace(
                capability,
                enabled=True,
                reasons=[],
                destructive=True,
                requires_confirmation=True,
                can_auto_execute=False,
                decision_boundary=(
                    capability.decision_boundary or "recovery_confirmation"
                ),
            )
            continue
        if name in UNRELIABLE_STATE_ALLOWED_COMMAND_NAMES:
            capabilities[name] = replace(
                capability,
                enabled=True,
                reasons=[],
            )
            continue
        capabilities[name] = replace(
            capability,
            enabled=False,
            reasons=[reason, *capability.reasons],
            can_auto_execute=False,
        )
    return CapabilityPolicy(capabilities)


def _unreliable_state_reason(read_errors: list[str]) -> str:
    reason = "Backend state could not be verified. Refresh or reset the session."
    if read_errors:
        reason = f"{reason} ({read_errors[0]})"
    return reason


def _interpretation_apply_blockers(
    state: ApplicationStateSnapshot, raw_edit_reasons: list[str]
) -> list[str]:
    interpretation = state.interpretation
    reasons: list[str] = []
    if not interpretation.has_validation_decision:
        reasons.append("Validate an interpretation before applying it.")
    if interpretation.validation_decision == "blocked":
        reasons.append("Interpretation is blocked.")
        reasons.extend(interpretation.blocked_reasons)
    reasons.extend(raw_edit_reasons)
    if (
        interpretation.has_applied_interpretation
        and not interpretation.has_pending_candidate
    ):
        reasons.append("Interpretation has already been applied.")
    return reasons


def _split_blockers(
    state: ApplicationStateSnapshot, label_blockers: list[str]
) -> list[str]:
    reasons = []
    if not _has_usable_epoch_payload(state):
        reasons.append("Create EEG epochs before building the training dataset.")
    reasons.extend(label_blockers)
    return reasons


def _clear_dataset_blockers(state: ApplicationStateSnapshot) -> list[str]:
    active_dataset = state.active_dataset
    active_training = state.active_training
    reasons = []
    if (
        not active_dataset.has_datasets
        and not active_dataset.has_saved_split
        and not state.dataset.generator_exists
        and not active_training.has_trainer
    ):
        reasons.append(
            "No generated datasets or training plans to clear.",
        )
    return reasons


def _training_blockers(
    state: ApplicationStateSnapshot, label_blockers: list[str]
) -> list[str]:
    active_dataset = state.active_dataset
    active_training = state.active_training
    reasons = []
    if not active_dataset.has_raw_data:
        reasons.append("Load raw data before training.")
    if not active_dataset.has_saved_split:
        reasons.append("Save a valid data splitting specification before training.")
    reasons.extend(label_blockers)
    if not active_training.has_model:
        reasons.append("Select a model before training.")
    if not active_training.has_training_option:
        reasons.append("Configure training options before training.")
    reasons.extend(_dataset_split_blockers(state))
    reasons.extend(_model_epoch_blockers(state))
    return reasons


def _evaluation_blockers(state: ApplicationStateSnapshot) -> list[str]:
    reasons = []
    if state.evaluation.total_plans == 0:
        reasons.append("Create a training plan before evaluating results.")
    elif state.evaluation.finished_runs == 0:
        reasons.append("Complete at least one training run before evaluating results.")
    return reasons


def _visualization_blockers(state: ApplicationStateSnapshot) -> list[str]:
    reasons = []
    if (
        not state.active_dataset.has_epoch_data
        and state.evaluation.finished_runs == 0
        and not state.visualization.saliency_available
    ):
        reasons.append(
            "Create EEG epochs, complete training, or configure saliency before "
            "opening visualization views."
        )
    return reasons


def _saliency_blockers(state: ApplicationStateSnapshot) -> list[str]:
    reasons = []
    if not (
        state.active_dataset.has_epoch_data
        or state.active_dataset.has_datasets
        or state.active_training.has_trainer
        or (
            state.active_training.has_model
            and state.active_training.has_training_option
        )
    ):
        reasons.append(
            "Create EEG epochs, build the training dataset, or select a model "
            "and training settings before querying saliency readiness."
        )
    return reasons


def _raw_edit_blockers(state: ApplicationStateSnapshot) -> list[str]:
    active_dataset = state.active_dataset
    active_training = state.active_training
    reasons = []
    if state.preprocessed.operations:
        reasons.append(
            "Reset preprocessing before changing raw files, labels, or metadata."
        )
    if active_dataset.has_epoch_data or active_dataset.has_datasets:
        reasons.append(
            "Reset the session before changing raw files, labels, or metadata "
            "after EEG epochs are created or a training dataset is generated."
        )
    if active_training.has_trainer:
        reasons.append(
            "Reset the session before changing raw files, labels, or metadata "
            "after trainer creation."
        )
    if active_dataset.is_locked:
        reasons.append(
            "Dataset is locked by downstream preprocessing. Reset before editing "
            "raw files, labels, or metadata."
        )
    return reasons


def _dataset_split_blockers(state: ApplicationStateSnapshot) -> list[str]:
    audit = state.dataset.last_split_attempt.get("audit")
    if not isinstance(audit, dict):
        return []
    issues = audit.get("issues")
    if not isinstance(issues, list):
        return []
    reasons: list[str] = []
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        message = str(issue.get("message", "")).strip()
        if (
            str(issue.get("severity", "")).lower() != "error"
            and " split is empty" not in message
        ):
            continue
        if message:
            reasons.append(f"Resolve dataset split audit before training: {message}")
    return reasons


def _epoch_context_blockers(state: ApplicationStateSnapshot) -> list[str]:
    from .epoch_context import (  # noqa: PLC0415
        EPOCH_CONTEXT_AVAILABILITY_KEY,
        EpochContextAvailabilityCode,
        validated_epoch_context_availability,
    )

    availability_payload = state.preprocessed.diagnostics.get(
        EPOCH_CONTEXT_AVAILABILITY_KEY
    )
    if not isinstance(availability_payload, dict):
        return []
    try:
        availability = validated_epoch_context_availability(
            {EPOCH_CONTEXT_AVAILABILITY_KEY: availability_payload}
        )
    except ValueError:
        return []
    if (
        availability.code
        is not EpochContextAvailabilityCode.SAMPLING_FREQUENCY_MISMATCH
    ):
        return []
    return [availability.reason]


def _model_epoch_blockers(state: ApplicationStateSnapshot) -> list[str]:
    if not (
        state.active_dataset.has_epoch_data
        and state.active_dataset.has_saved_split
        and state.active_training.has_model
        and state.active_training.has_training_option
    ):
        return []
    samples = state.epoch.n_times
    sfreq = state.epoch.sfreq
    if samples is None or sfreq is None:
        return []
    requirement = minimum_samples_for_model(
        state.training.model_name,
        sfreq=sfreq,
        model_params=state.training.model_params,
    )
    if requirement is None:
        return []
    if requirement.unsupported_reason:
        return [requirement.unsupported_reason]
    if samples >= requirement.min_samples:
        return []
    duration = float(samples) / float(sfreq)
    return [
        (
            f"{requirement.model_name} needs at least {requirement.min_samples} "
            f"samples ({requirement.min_duration_seconds:.2f}s at {float(sfreq):g}Hz); "
            f"current EEG epoch has {samples} samples ({duration:.2f}s). "
            "Increase the EEG epoch window, lower sampling rate, or choose "
            "another model."
        )
    ]


def _supervised_label_blockers(state: ApplicationStateSnapshot) -> list[str]:
    interpretation = state.interpretation
    handoff = (
        interpretation.epoch_handoff
        if interpretation.has_applied_interpretation
        else None
    )
    reasons: list[str] = []
    if handoff:
        if handoff.get("supervised_ready"):
            return []
        blockers = handoff.get("supervised_blockers")
        if isinstance(blockers, list):
            reasons = [str(item).strip() for item in blockers if str(item).strip()]
        if reasons:
            # Only typed missing defaults can be resolved by explicit epoch selection.
            codes = decode_epoch_handoff_blocker_codes(
                handoff.get("supervised_blocker_codes"), expected_count=len(reasons)
            )
            if not codes or not _MISSING_IMPORT_DEFAULT_BLOCKER_CODES.issuperset(codes):
                return reasons

    if _has_usable_epoch_payload(state):
        epoch_reasons = _epoch_label_blockers(state.epoch)
        if epoch_reasons or reasons:
            return epoch_reasons
    # An unexplained handoff must stay blocked, even with a valid epoch.
    if handoff and not reasons:
        return ["No class labels are available for supervised workflows."]
    return reasons


def _has_usable_epoch_payload(state: ApplicationStateSnapshot) -> bool:
    epoch_count = state.epoch.epoch_count
    return bool(
        state.active_dataset.has_epoch_data
        and state.epoch.available
        and state.epoch.exists
        and isinstance(epoch_count, int)
        and not isinstance(epoch_count, bool)
        and epoch_count > 0
    )


def _epoch_label_blockers(epoch: EpochStateSnapshot) -> list[str]:
    """Check a materialized epoch once, reporting insufficient classes first."""
    invalid = ["EEG epoch class-label mapping is incomplete or invalid."]
    if not isinstance(epoch.event_ids, dict):
        return invalid
    labels = {str(label).strip() for label in epoch.event_ids}
    if len(labels - {""}) < MINIMUM_SUPERVISED_CLASS_COUNT:
        return [insufficient_usable_classes_message(labels)]

    identifiers = epoch.event_ids.values()
    if "" in labels or any(
        isinstance(value, bool) or not isinstance(value, int) for value in identifiers
    ):
        return invalid
    names = [str(name).strip() for name in epoch.event_names]
    if (
        len(set(identifiers)) < MINIMUM_SUPERVISED_CLASS_COUNT
        or len(names) != len(labels)
        or set(names) != labels
    ):
        return invalid
    return []
