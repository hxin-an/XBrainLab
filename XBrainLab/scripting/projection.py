"""Render a Python session from the applied review and live recording history."""

from __future__ import annotations

from operator import attrgetter
from pathlib import Path
from typing import TYPE_CHECKING, Any, assert_never

from XBrainLab.backend.application.commands import (
    ApplySmartParseCommand,
    ConfigureTrainingCommand,
    CreateEpochCommand,
    PreprocessCommand,
    PreprocessOperation,
    RemoveFilesCommand,
)
from XBrainLab.backend.application.data_table_service import DataTableCommandService
from XBrainLab.backend.application.state import DatasetSplitLifecycle
from XBrainLab.backend.application.training_snapshot import (
    model_name,
    training_option_snapshot,
)
from XBrainLab.backend.dataset.state import retained_recordings
from XBrainLab.backend.load_data.path_identity import lexical_path_identity
from XBrainLab.backend.load_data.recipe import (
    build_import_recipe,
    choices_from_import_recipe,
    load_import_recipe,
)
from XBrainLab.backend.saliency.policy import (
    DEFAULT_ADVANCED_SALIENCY_PARAMS,
    saliency_command_params_from_configured,
)
from XBrainLab.backend.splitting.config import DEFAULT_SPLIT_SEED
from XBrainLab.backend.splitting.options import SplitUnit
from XBrainLab.backend.splitting.specification import DatasetSplitSpecification
from XBrainLab.backend.training.state import PostTrainingSaliencyPhase
from XBrainLab.scripting import SPLIT_AMOUNTS, TRAINING_MODES, default_saliency_profile
from XBrainLab.scripting.render import (
    render_import_call,
    render_session,
    session_call,
    source_assignment,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from XBrainLab.backend.application.data_interpretation_state import (
        ImportReplaySource,
    )
    from XBrainLab.backend.application.montage_preparation_lifecycle import (
        EffectiveMontage,
    )
    from XBrainLab.backend.application.state import (
        ApplicationStateSnapshot,
        SaliencyRunCoverageSnapshot,
    )
    from XBrainLab.backend.application.training_runtime import (
        TrainingProjectionReadPort,
    )
    from XBrainLab.backend.dataset.recording import Raw
    from XBrainLab.backend.training.model_holder import ModelHolder
    from XBrainLab.backend.training.record import TrainRecord
    from XBrainLab.backend.training.training_plan import TrainingPlanHolder

    _PlanRecords = tuple[TrainingPlanHolder, list[TrainRecord]]


EMPTY_STUDY_MESSAGE = "Import EEG data and apply its review to create a script."


def check_script_recipe(origin: ImportReplaySource) -> str:
    """Verify the saved file against the original, committed import decision."""
    path = origin.recipe_path
    if not path:
        return "The recipe used for the active recordings is unavailable."
    candidate = origin.candidate
    try:
        if not Path(path).is_file():
            return "The recipe used for the active recordings is unavailable."
        saved = load_import_recipe(path)
        # Apply adds label-import history. Compare only inputs consumed by reload.
        current = build_import_recipe(
            recipe_id=candidate.choices["recipe_id"],
            applied=origin.applied,
            warnings=candidate.warnings,
            content_identity=candidate.content_identity,
        )
        if (
            saved.source_path != current.source_path
            or saved.source_kind != current.source_kind
            or saved.content_identity.get("scope_sha256")
            != current.content_identity.get("scope_sha256")
            or choices_from_import_recipe(saved) != choices_from_import_recipe(current)
        ):
            return "The import recipe has changed since it was applied."
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return "The recipe used for the active recordings cannot be read."
    return ""


def _project_without_recordings(
    state: ApplicationStateSnapshot, training_runtime: TrainingProjectionReadPort
) -> tuple[str, str]:
    """Allow training configuration scripts, but never skip a pending review."""
    if state.interpretation.latest_scan_id is not None:
        return "", "Apply or discard the pending import review before running."
    if not (
        state.training.has_model
        or state.training.has_training_option
        or state.visualization.saliency_configured
    ):
        return "", EMPTY_STUDY_MESSAGE
    steps: list[str] = []
    try:
        blocker = _project_training(state, training_runtime, steps)
        return render_session(steps), blocker
    except (TypeError, ValueError, OverflowError, RecursionError):
        return (
            "",
            "The saved configuration cannot be represented in a Python script.",
        )


def project_python_script(
    loaded: Sequence[Raw],
    processed: Sequence[Raw],
    origin: ImportReplaySource | None,
    state: ApplicationStateSnapshot,
    training_runtime: TrainingProjectionReadPort,
    montage: EffectiveMontage | None,
) -> tuple[str, str]:
    """Read the active applied candidate while the calling service holds its lock."""
    if not loaded:
        return _project_without_recordings(state, training_runtime)
    if origin is None:
        return "", "The active recordings have no applied import review to replay."
    applied, candidate = origin.applied, origin.candidate
    try:
        retained, table_calls = _project_recording_table(origin)
    except (ValueError, TypeError, OverflowError):
        return "", "The recording-table edits cannot be represented in Python."
    mismatch = _recording_mismatch(origin, retained, loaded, processed)
    if mismatch:
        return "", mismatch

    if candidate.choices.get("recipe_id"):
        # Recipe-derived choices alone cannot replay the saved-input checks.
        path = origin.recipe_path
        if not path:
            return "", "The recipe used for the active recordings is unavailable."
        assignment = source_assignment("IMPORT_RECIPE", path)
        approval = ", confirmed=True" if applied.confirmations else ""
        import_call = f"session.load_recipe(IMPORT_RECIPE{approval})"
        import_details = ""
    else:
        try:
            import_call, import_details = render_import_call(
                candidate,
                origin.source_kind,
                origin.source_hint,
                bool(applied.confirmations),
            )
        except (TypeError, ValueError):
            return "", "The applied review contains choices that cannot be serialized."
        assignment = source_assignment("EEG_SOURCE", candidate.source_path)
    steps = [import_call, *table_calls]
    imported_bids = _project_layout_preparation(origin, state, steps)
    try:
        blocker = _project_preprocessing(
            processed,
            steps,
            needs_epoch_command=state.epoch.exists
            and any(row.is_raw() for row in loaded),
        ) or _project_analysis(
            state,
            training_runtime,
            steps,
            montage,
            imported_bids,
        )
    except (TypeError, ValueError, OverflowError, RecursionError):
        blocker = (
            "Some settings in this study cannot be represented in a Python script."
        )
    return render_session(steps, assignment, import_details), blocker


def _project_layout_preparation(
    origin: ImportReplaySource, state: ApplicationStateSnapshot, steps: list[str]
) -> bool:
    """Replay automatic discovery before preprocessing and preserve manual fallback."""
    automatic_layout = state.electrode_layout.source == "bids"
    retained_layout = state.electrode_layout.bids_restore_available
    discovers_layout = origin.source_kind == "bids" or any(
        isinstance(edit, RemoveFilesCommand) for edit in origin.table_edits
    )
    if (automatic_layout or retained_layout) and not discovers_layout:
        # A reset can discover sidecars for an individually imported EEG file.
        steps.append("session.reset_preprocess(confirmed=True)")
    if automatic_layout:
        steps.append("session.wait_for_bids_layout()")
    return discovers_layout or retained_layout


def _recording_mismatch(
    origin: ImportReplaySource,
    retained: list[str],
    loaded: Sequence[Raw],
    processed: Sequence[Raw],
) -> str:
    if any(
        [row.get_filepath() for row in rows] != retained for rows in (loaded, processed)
    ):
        return "The active recording list differs from the applied import review."

    expected_files = {
        lexical_path_identity(item["path"]): item["sha256"]
        for item in origin.candidate.content_identity.get("files", [])
        if item.get("role") == "selected_eeg"
    }
    for path, original, current in zip(retained, loaded, processed, strict=True):
        expected = expected_files.get(lexical_path_identity(path))
        for recording in (original, current):
            identity = recording.get_source_content_identity()
            if not identity or identity["sha256"] != expected:
                return "The active EEG does not match the reviewed source identity."

    return ""


def _project_recording_table(origin: ImportReplaySource) -> tuple[list[str], list[str]]:
    """Keep the original import order when replaying successive table row edits."""
    retained = list(origin.applied.loaded_files)
    table_calls = []
    for edit in origin.table_edits:
        if isinstance(edit, RemoveFilesCommand):
            indices = [int(i) for i in edit.indices]
            retained = retained_recordings(retained, indices)
            table_calls.append(session_call("remove_recordings", {"indices": indices}))
        elif isinstance(edit, ApplySmartParseCommand):
            result = DataTableCommandService.normalize_smart_parse_results(edit.results)
            table_calls.append(
                session_call(
                    "apply_filename_metadata",
                    {"results": {path: list(pair) for path, pair in result.items()}},
                )
            )
        else:
            updates = [
                {key: value for key, value in vars(row).items() if value is not None}
                for row in DataTableCommandService.metadata_updates(edit)
            ]
            table_calls.append(
                session_call("set_recording_metadata", {"updates": updates})
            )

    return retained, table_calls


def _project_preprocessing(
    rows: Sequence[Raw],
    calls: list[str],
    *,
    needs_epoch_command: bool,
) -> str:
    commands = rows[0].preprocess_commands
    if any(row.preprocess_commands != commands for row in rows):
        return "Recordings have different preprocessing histories."
    if any(row.has_untracked_preprocessing for row in rows):
        return "The recordings contain additional preprocessing or epoching steps."
    for command in commands:
        if isinstance(command, CreateEpochCommand):
            needs_epoch_command = False
            if command.confirmation_receipt:
                calls.append(
                    "# Review BIDS event durations again when replaying this window."
                )
            calls.append(session_call("create_epochs", _epoch_arguments(command)))
            continue
        call = _preprocess_call(command)
        if not call:
            operation = PreprocessOperation(command.operation).value
            if command.notch_freq:
                operation += " with notch filtering"
            return f"Python export does not support the applied {operation} operation."
        calls.append(call)
    if needs_epoch_command:
        return "The epoch settings are unavailable for Python export."
    return ""


def _epoch_arguments(command: CreateEpochCommand) -> dict[str, Any]:
    # MNE can return NumPy string labels. Emit native Python literals.
    events = command.event_ids
    args: dict[str, Any] = {}
    if isinstance(events, dict):
        args["event_codes"] = {str(name): int(code) for name, code in events.items()}
    else:
        args["event_names"] = None if events is None else [str(name) for name in events]
    args.update(start_s=command.t_min, end_s=command.t_max)
    if command.baseline is not None:
        args["baseline"] = tuple(command.baseline)
    return args


def _preprocess_call(command: PreprocessCommand) -> str:
    operation = PreprocessOperation(command.operation)
    match operation:
        case PreprocessOperation.STANDARD:
            options = {
                "low_freq": command.low_freq,
                "high_freq": command.high_freq,
                "notch_freq": command.notch_freq,
                "rate": command.rate,
                "channels": command.channels,
                "normalization": command.method,
            }
            return session_call(
                "standard_preprocess",
                {k: v for k, v in options.items() if v is not None},
            )
        case PreprocessOperation.BANDPASS:
            args = {"low_freq": command.low_freq, "high_freq": command.high_freq}
            if command.notch_freq is not None:
                args["notch_freq"] = command.notch_freq
            return session_call("filter", args)
        case PreprocessOperation.NOTCH:
            return session_call("notch", {"frequency": command.notch_freq})
        case PreprocessOperation.RESAMPLE:
            return session_call("resample", {"rate": command.rate})
        case PreprocessOperation.NORMALIZE:
            return session_call("normalize", {"method": command.method})
        case PreprocessOperation.REREFERENCE:
            return session_call(
                "rereference", {"reference": command.channels or command.method}
            )
        case (
            PreprocessOperation.SELECT_CHANNELS | PreprocessOperation.CHANNEL_SELECTION
        ):
            return session_call("select_channels", {"channels": command.channels})
        case PreprocessOperation.SET_MONTAGE:
            # Confirmed electrode geometry is projected from the applied layout.
            return ""
    assert_never(operation)


def _project_analysis(
    state: ApplicationStateSnapshot,
    training_runtime: TrainingProjectionReadPort,
    calls: list[str],
    montage: EffectiveMontage | None,
    imported_bids: bool,
) -> str:
    if state.electrode_layout.source == "manual":
        if montage is None or montage.source != "manual":
            return "The active manual electrode layout is unavailable."
        layout: dict[str, Any] = {
            "channels": list(montage.channel_names),
            "positions_m": [list(xyz) for xyz in montage.positions_m],
            "electrode_names": list(montage.electrode_names),
            "name": montage.name,
        }
        if imported_bids:
            layout["keep_bids_layout"] = state.electrode_layout.bids_restore_available
        calls.append(session_call("set_electrode_layout", layout))
    if state.dataset.split_spec_saved or state.dataset.count:
        if state.dataset.split_lifecycle not in {
            DatasetSplitLifecycle.SAVED,
            DatasetSplitLifecycle.VERIFIED,
        }:
            return "The current dataset split has no completed specification to export."
        if state.dataset.split_materialized and not state.training.has_trainer:
            return (
                "The generated datasets have no corresponding training run to replay."
            )
        spec = DatasetSplitSpecification.from_payload(state.dataset.split_specification)
        split = _split_arguments(spec)
        calls.append(session_call("split_data", split))

    return _project_training(state, training_runtime, calls)


def _project_training(
    state: ApplicationStateSnapshot,
    runtime: TrainingProjectionReadPort,
    calls: list[str],
) -> str:
    training = state.training
    if training.is_running:
        return "Reopen Python Script when training finishes."
    context = runtime.resource_context()
    model = context.model_holder
    current = _training_arguments(
        model, training_option_snapshot(context.training_option)
    )
    if current is None:
        return "The configured model is unavailable in the Python model catalog."
    if not training.has_trainer:
        if current:
            calls.append(session_call("configure_training", current))
        if state.visualization.saliency_configured:
            calls.append(
                session_call(
                    "configure_saliency",
                    _saliency_arguments(state.visualization.saliency_params),
                )
            )
        return ""
    if not training.terminal_outcome.successful:
        return "Complete a training run to export its results."
    plans = runtime.training_plan_holders()
    width = len(context.datasets)
    if (
        not plans
        or not width
        or len(plans) % width
        or training.terminal_outcome.run is None
        or training.terminal_outcome.run.run_id != len(plans) // width
        or training.plan_count != len(plans)
        or training.run_count != sum(plan.option.repeat_num for plan in plans)
        or training.run_count != training.finished_run_count
    ):
        return "The current settings cannot replay the completed training run."

    # Validate and export the same repetitions, taking each plan snapshot once.
    snapshots = tuple((plan, plan.get_plans()) for plan in plans)
    rounds = _training_rounds(snapshots, context.datasets)
    if isinstance(rounds, str):
        return rounds

    round_calls = [session_call("train", args) for args in rounds]
    blocker = _project_saliency(state, snapshots, width, round_calls, rounds[0])
    calls.extend(round_calls)
    if not blocker and current != rounds[-1]:
        calls.append(session_call("configure_training", current))
    return blocker


def _training_rounds(
    plans: tuple[_PlanRecords, ...],
    datasets: tuple[Any, ...],
) -> list[dict[str, Any]] | str:
    """Verify every fold belongs to the same round, model and training options."""
    width = len(datasets)
    rounds = []
    round_ids = set()
    for start in range(0, len(plans), width):
        group = plans[start : start + width]
        first, _ = group[0]
        round_id = first.training_round_id
        if (
            not round_id
            or round_id in round_ids
            or any(
                plan.training_round_id != round_id
                or plan.dataset is not dataset
                or plan.model_holder is not first.model_holder
                or plan.option is not first.option
                or len(records) != plan.option.repeat_num
                for (plan, records), dataset in zip(group, datasets, strict=True)
            )
        ):
            return "The training rounds do not match the current dataset split."
        round_ids.add(round_id)
        args = _training_arguments(
            first.model_holder, training_option_snapshot(first.option)
        )
        if args is None:
            return "The current settings cannot replay the completed training run."
        rounds.append(args)
    return rounds


def _saliency_arguments(configured: dict[str, Any]) -> dict[str, Any]:
    params = saliency_command_params_from_configured(configured)
    methods = params["methods"]
    arguments = {"methods": methods}
    # An explicitly empty profile preserves a manually selected recommended pair.
    profile = params.get("profile", "")
    if profile != default_saliency_profile(methods):
        arguments["profile"] = profile
    for method in methods:
        overrides = {
            key: value
            for key, value in params.get(method, {}).items()
            if DEFAULT_ADVANCED_SALIENCY_PARAMS.get(key) != value
        }
        if overrides:
            arguments.setdefault("method_params", {})[method] = overrides
    return arguments


def _record_saliency(
    run: SaliencyRunCoverageSnapshot, record: TrainRecord
) -> dict[str, dict[str, Any]] | None:
    """Return effective settings for available methods, rejecting partial results."""
    # The primary metrics may stay on Test when Saliency needs Validation.
    evaluation = record.get_saliency_eval_record()
    params = {}
    for method in run.methods:
        if any(c.store_key is not None and not c.available for c in method.classes):
            return None
        if not method.available:
            continue
        if evaluation is None:
            return None
        effective = evaluation.saliency_method_parameters.get(method.method)
        if not isinstance(effective, dict):
            return None
        params[method.method] = effective
    return params


# Each method is replayed at the last round covered by its saved settings.
_SaliencyRounds = dict[str, tuple[int, dict[str, Any]]]


def _saliency_rounds(
    state: ApplicationStateSnapshot,
    plans: tuple[_PlanRecords, ...],
    width: int,
    completed: Sequence[str],
) -> _SaliencyRounds | None:
    """Match each stored run once and find the last complete round per method."""
    coverage = state.visualization.saliency_coverage
    if len(coverage) != state.training.run_count:
        return None
    records = (
        (index, repeat, plan, record)
        for index, (plan, rows) in enumerate(plans)
        for repeat, record in enumerate(rows)
    )
    rounds: _SaliencyRounds = {}
    previous: set[str] | None = None
    previous_round = 0
    ordered = sorted(coverage, key=attrgetter("plan_index", "run_index"))
    for run, (index, repeat, plan, record) in zip(ordered, records, strict=True):
        round_number = index // width + 1
        params = _record_saliency(run, record)
        if params is None or (run.plan_index, run.run_index) != (index, repeat):
            return None
        current = set(params)
        if not current and plan.get_saliency_evaluation_split(record) is None:
            continue
        # A compute call covers all eligible runs to date. Later rounds may
        # drop a method, but a method cannot reappear after a gap.
        if previous is not None and (
            not current <= previous
            or (previous_round == round_number and current != previous)
        ):
            return None
        for name, effective in params.items():
            if name in rounds and rounds[name][1] != effective:
                return None
            rounds[name] = (round_number, effective)
        previous, previous_round = current, round_number
    # A successful computation can include trailing rounds without eligible splits.
    for method in completed:
        if not previous or method not in previous:
            return None
        rounds[method] = (len(plans) // width, rounds[method][1])
    return rounds


def _project_saliency(
    state: ApplicationStateSnapshot,
    plans: tuple[_PlanRecords, ...],
    width: int,
    round_calls: list[str],
    first_training: dict[str, Any],
) -> str:
    view = state.visualization
    status = view.post_training_saliency
    if status.phase not in {
        PostTrainingSaliencyPhase.SUCCEEDED,
        PostTrainingSaliencyPhase.IDLE,
    }:
        return "Only successfully computed saliency can be exported."
    if not view.saliency_configured and not view.saliency_available:
        return ""
    blocker = "The computed saliency settings cannot be replayed by this script."
    if not view.saliency_params:
        return blocker
    latest = _saliency_arguments(view.saliency_params)
    completed = status.phase == PostTrainingSaliencyPhase.SUCCEEDED
    if completed and (
        status.run != state.training.terminal_outcome.run
        or status.methods != tuple(latest["methods"])
    ):
        return blocker
    coverage = _saliency_rounds(
        state, plans, width, status.methods if completed else ()
    )
    if coverage is None or (completed and not coverage):
        return blocker
    last = max((index for index, _ in coverage.values()), default=len(round_calls))
    if any(p.saliency_params != view.saliency_params for p, _ in plans[: last * width]):
        return blocker
    if not coverage:
        # A pre-training configuration has no saliency artifacts or completion event.
        round_calls[:1] = [
            session_call("configure_training", first_training),
            session_call("configure_saliency", latest),
            "session.start_training()",
        ]
        return ""
    selected = set(latest["methods"])
    if any(
        coverage.get(method) != (last, view.saliency_params.get(method, {}))
        for method in selected
    ):
        return blocker
    if not completed and last == len(round_calls):
        return blocker

    _append_saliency_calls(round_calls, latest, coverage, last)
    return ""


def _append_saliency_calls(
    round_calls: list[str], latest: dict[str, Any], coverage: _SaliencyRounds, last: int
) -> None:
    # Append retained methods to the last training round that covers them.
    # The most recent selection must remain active even when a round has both.
    retained: dict[int, dict[str, Any]] = {}
    for method, (index, effective) in coverage.items():
        if method not in latest["methods"]:
            retained.setdefault(index, {})[method] = effective
    for index, params in retained.items():
        args = _saliency_arguments({"methods": list(params), **params})
        round_calls[index - 1] += "\n" + session_call("compute_saliency", args)
    round_calls[last - 1] += "\n" + session_call("compute_saliency", latest)


def _split_arguments(spec: DatasetSplitSpecification) -> dict[str, Any]:
    # The same specification validator governs the desktop and script entry points.
    config = spec.to_config()
    args: dict[str, Any] = {"training_mode": TRAINING_MODES[config.train_type]}
    for name, rules in (
        ("test", config.test_splitter_list),
        ("validation", config.val_splitter_list),
    ):
        for rule in rules:
            args[f"{name}_by"] = rule.split_type.name.lower()
            unit = rule.split_unit
            if unit is None:
                raise ValueError("Unknown split unit.")
            amount = str(rule.value_var)
            args[f"{name}_{SPLIT_AMOUNTS[unit]}"] = (
                float(amount) if unit is SplitUnit.RATIO else int(amount)
            )
    if spec.seed != DEFAULT_SPLIT_SEED:
        args["seed"] = spec.seed
    return args


def _training_arguments(
    model: ModelHolder | None,
    options: dict[str, Any],
) -> dict[str, Any] | None:
    args: dict[str, object] = {}
    if model is not None:
        if model.provider == "legacy-braindecode" and model.model_id.startswith(
            "legacy.braindecode."
        ):
            args["model"] = model.model_id
        elif model.provider in {
            "xbrainlab",
            "braindecode",
        } and model.model_id.startswith(model.provider + "."):
            args["model"] = model_name(model)
        else:
            return None
        params = model.model_params_map
        if params:
            args["model_params"] = params
        if model.pretrained_weight_path:
            args["pretrained_weight_path"] = str(model.pretrained_weight_path)
    if not options:
        return args

    from XBrainLab.backend.training.option import TrainingEvaluation  # noqa: PLC0415

    args.update(
        epochs=options["epoch"],
        batch_size=options["batch_size"],
        learning_rate=options["learning_rate"],
        optimizer=options["optimizer"],
        seed=options["seed"],
        device=options["device"],
        output_dir=options["output_dir"],
    )
    defaults = ConfigureTrainingCommand(
        evaluation_option=TrainingEvaluation.LAST_EPOCH.value
    )
    for key in (
        "repeat",
        "evaluation_option",
        "optimizer_params",
        "class_weight_mode",
        "custom_class_weights",
        "early_stopping_enabled",
        "early_stopping_patience",
        "early_stopping_min_delta",
    ):
        if options[key] != getattr(defaults, key):
            args[key] = options[key]
    if options["checkpoint_epoch"]:
        args["save_checkpoints_every"] = options["checkpoint_epoch"]
    return args
