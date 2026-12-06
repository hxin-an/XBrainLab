"""Render a Python session from the applied review and live recording history."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
from pprint import pformat
from textwrap import indent
from typing import TYPE_CHECKING, Any

from XBrainLab.backend.dataset.data_splitter import DEFAULT_SPLIT_SEED
from XBrainLab.backend.dataset.option import SplitUnit
from XBrainLab.backend.training_state_contract import PostTrainingSaliencyPhase

from .commands import (
    ApplySmartParseCommand,
    CreateEpochCommand,
    PreprocessCommand,
    PreprocessOperation,
    RemoveFilesCommand,
)
from .data_interpretation_path_identity import lexical_path_identity
from .data_interpretation_recipe import (
    build_import_recipe,
    choices_from_import_recipe,
    load_import_recipe,
)
from .data_table_service import DataTableCommandService
from .dataset_split_preview import DatasetSplitSpecification
from .runtime import get_initialized_application_service
from .saliency_policy import (
    DEFAULT_ADVANCED_SALIENCY_PARAMS,
    RECOMMENDED_SALIENCY_METHODS,
    saliency_command_params_from_configured,
)
from .state import DatasetSplitLifecycle
from .training_snapshot import model_name, training_option_snapshot

if TYPE_CHECKING:
    from XBrainLab.backend.study import Study
    from XBrainLab.backend.training.model_holder import ModelHolder
    from XBrainLab.backend.training.training_plan import TrainingPlanHolder

    from .data_interpretation_candidate import InterpretationCandidate
    from .data_interpretation_state import (
        DataInterpretationSessionState,
        ImportReplaySource,
    )
    from .montage_preparation_lifecycle import EffectiveMontage
    from .state import ApplicationStateSnapshot
    from .training_runtime import TrainingProjectionReadPort


EMPTY_STUDY_MESSAGE = "Import EEG data and apply its review to create a script."


def preview_python_script(study: Study) -> tuple[str, str]:
    """Return editable Python and a reason when full session export is unavailable."""
    service = get_initialized_application_service(study)
    if service is None:
        return "", EMPTY_STUDY_MESSAGE
    return service.get_python_script_preview()


def project_python_script(
    study: Study,
    interpretation: DataInterpretationSessionState | None,
    state: ApplicationStateSnapshot,
    training_runtime: TrainingProjectionReadPort,
    montage: EffectiveMontage | None,
) -> tuple[str, str]:
    """Read the active applied candidate while the calling service holds its lock."""
    if not study.loaded_data_list:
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
            return _render_session(steps), blocker
        except (TypeError, ValueError, OverflowError, RecursionError):
            return (
                "",
                "The saved configuration cannot be represented in a Python script.",
            )
    origin = (
        interpretation.import_replay_source() if interpretation is not None else None
    )
    if origin is None:
        return "", "The active recordings have no applied import review to replay."
    applied, candidate = origin.applied, origin.candidate
    try:
        retained, table_calls = _project_recording_table(origin)
    except (ValueError, TypeError, OverflowError):
        return "", "The recording-table edits cannot be represented in Python."
    loaded_paths = [row.get_filepath() for row in study.loaded_data_list]
    current_paths = [row.get_filepath() for row in study.preprocessed_data_list]
    if loaded_paths != retained or current_paths != loaded_paths:
        return "", "The active recording list differs from the applied import review."

    expected_files = {
        lexical_path_identity(item["path"]): item["sha256"]
        for item in candidate.content_identity.get("files", [])
        if item.get("role") == "selected_eeg"
    }
    for recording in (*study.loaded_data_list, *study.preprocessed_data_list):
        identity = recording.get_source_content_identity()
        expected = expected_files.get(lexical_path_identity(recording.get_filepath()))
        if not identity or identity["sha256"] != expected:
            return "", "The active EEG does not match the reviewed source identity."

    recipe_id = candidate.choices.get("recipe_id")
    if recipe_id:
        # Recipe-derived choices alone cannot replay the saved-input checks.
        path = origin.recipe_path
        if not path:
            return "", "The recipe used for the active recordings is unavailable."
        try:
            if not Path(path).is_file():
                return "", "The recipe used for the active recordings is unavailable."
            saved = load_import_recipe(path)
            # Apply adds label-import history. Compare the settings consumed on
            # reload, through the same projection used by the desktop recipe writer.
            current = build_import_recipe(
                recipe_id=recipe_id,
                applied=applied,
                warnings=candidate.warnings,
                content_identity=candidate.content_identity,
            )
            if (
                saved.source_path != current.source_path
                or saved.source_kind != current.source_kind
                or saved.content_identity.get("scope_sha256")
                != current.content_identity.get("scope_sha256")
                or choices_from_import_recipe(saved)
                != choices_from_import_recipe(current)
            ):
                return "", "The import recipe has changed since it was applied."
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RecursionError,
        ):
            return "", "The recipe used for the active recordings cannot be read."
        assignment = _source_assignment("IMPORT_RECIPE", path)
        approval = ", confirmed=True" if applied.confirmations else ""
        import_call = f"session.load_recipe(IMPORT_RECIPE{approval})"
        import_details = ""
    else:
        try:
            import_call, import_details = _import_call(
                candidate,
                origin.source_kind,
                origin.source_hint,
                bool(applied.confirmations),
            )
        except (TypeError, ValueError):
            return "", "The applied review contains choices that cannot be serialized."
        assignment = _source_assignment("EEG_SOURCE", candidate.source_path)
    steps = [import_call, *table_calls]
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
    try:
        blocker = _project_preprocessing(study, steps) or _project_analysis(
            study,
            state,
            training_runtime,
            steps,
            montage,
            discovers_layout or retained_layout,
        )
    except (TypeError, ValueError, OverflowError, RecursionError):
        blocker = (
            "Some settings in this study cannot be represented in a Python script."
        )
    return _render_session(steps, assignment, import_details), blocker


def _render_session(
    steps: list[str], assignment: str = "", import_details: str = ""
) -> str:
    workflow = indent(
        "\n".join(["session = Session()", *steps, "return session"]), "    "
    )
    preamble = "from XBrainLab import Session"
    if assignment:
        preamble += f"\n\n{assignment}"
    return (
        f"{preamble}\n\n\ndef build_session():\n{workflow}\n\n\n"
        f"{import_details}"
        'if __name__ == "__main__":\n'
        "    build_session().show_ui()\n"
    )


EMPTY_SESSION_SCRIPT = _render_session([])


def _project_recording_table(origin: ImportReplaySource) -> tuple[list[str], list[str]]:
    """Keep the original import order when replaying successive table row edits."""
    retained = list(origin.applied.loaded_files)
    table_calls = []
    for edit in origin.table_edits:
        if isinstance(edit, RemoveFilesCommand):
            indices = [int(i) for i in edit.indices]
            for index in sorted(set(indices), reverse=True):
                if 0 <= index < len(retained):
                    del retained[index]
            table_calls.append(_session_call("remove_recordings", {"indices": indices}))
        elif isinstance(edit, ApplySmartParseCommand):
            result = DataTableCommandService.normalize_smart_parse_results(edit.results)
            table_calls.append(
                _session_call(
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
                _session_call("set_recording_metadata", {"updates": updates})
            )

    return retained, table_calls


def _file_list_literal(paths: list[str]) -> str:
    if len(paths) < 3:
        return pformat(paths)
    return "[\n" + "".join(f"    {path!r},\n" for path in paths) + "]"


def _import_call(
    candidate: InterpretationCandidate,
    source_kind: str,
    source_hint: str,
    confirmed: bool,
) -> tuple[str, str]:
    single_file = source_kind == "file" and candidate.selected_eeg_files == [
        candidate.source_path
    ]
    choices = dict(candidate.choices)
    if single_file:
        choices.pop("selected_eeg_files", None)
    else:
        choices["selected_eeg_files"] = candidate.selected_eeg_files
    # Only plain review inputs may appear as Python literals in executable output.
    choices = json.loads(json.dumps(choices, allow_nan=False))

    arguments = ["EEG_SOURCE"]
    if source_hint != "auto" and not (single_file and source_hint == "file"):
        arguments.append(f"source_hint={source_hint!r}")
    if candidate.label_sources:
        arguments.append(f"label_sources={_file_list_literal(candidate.label_sources)}")
    simple_import = (
        single_file
        and not candidate.label_sources
        and choices.keys() <= {"skip_labels"}
    )
    if choices:
        if simple_import:
            arguments.append(f"choices={choices!r}")
        else:
            fields = []
            for key, value in choices.items():
                if (
                    key == "label_carrier_choices"
                    and isinstance(value, dict)
                    and len(value) >= 3
                ):
                    entries = [
                        f"{path!r}: {pformat(settings, sort_dicts=False, width=72)},"
                        for path, settings in value.items()
                    ]
                    literal = "{\n" + indent("\n".join(entries), "    ") + "\n}"
                elif (
                    key
                    in (
                        "selected_eeg_files",
                        "eeg_files",
                        "label_sources",
                        "required_label_carriers",
                        "excluded_label_carriers",
                    )
                    and isinstance(value, list)
                    and all(isinstance(item, str) for item in value)
                ):
                    literal = _file_list_literal(value)
                else:
                    literal = pformat(value, sort_dicts=False, width=72)
                fields.append(f"{key!r}: {literal},")
            arguments.append("choices={\n" + indent("\n".join(fields), "    ") + "\n}")
    if confirmed:
        arguments.append("confirmed=True")

    import_details = ""
    if simple_import:
        step = f"session.import_data({', '.join(arguments)})"
    else:
        step = "load_reviewed_recordings(session)"
        import_arguments = indent(",\n".join(arguments), "        ")
        import_details = (
            "def load_reviewed_recordings(session):\n"
            f"    session.import_data(\n{import_arguments},\n    )\n\n\n"
        )
    return step, import_details


def _source_assignment(name: str, path: str) -> str:
    """Keep a long source filename visible without changing the path literal."""
    assignment = f"{name} = {path!r}"
    directory, separator, filename = path.rpartition(os.sep)
    if len(assignment) <= 79 or not (separator and filename):
        return assignment
    return f"{name} = (\n    {directory + separator!r}\n    {filename!r}\n)"


def _project_preprocessing(study: Study, calls: list[str]) -> str:
    rows = study.preprocessed_data_list
    commands = rows[0].preprocess_commands
    if any(row.preprocess_commands != commands for row in rows):
        return "Recordings have different preprocessing histories."
    if any(
        len(row.get_preprocess_history()) != row.command_history_length for row in rows
    ):
        return "The recordings contain additional preprocessing or epoching steps."
    for command in commands:
        if isinstance(command, CreateEpochCommand):
            if command.confirmation_receipt:
                calls.append(
                    "# Review BIDS event durations again when replaying this window."
                )
            events = command.event_ids
            # MNE can return NumPy string labels. Emit native Python literals.
            if isinstance(events, dict):
                selection = {
                    "event_codes": {
                        str(name): int(code) for name, code in events.items()
                    }
                }
            else:
                selection = {
                    "event_names": None
                    if events is None
                    else [str(name) for name in events]
                }
            arguments: dict[str, Any] = {
                **selection,
                "start_s": command.t_min,
                "end_s": command.t_max,
            }
            if command.baseline is not None:
                # Preserve endpoint None values and expose a Python tuple.
                arguments["baseline"] = tuple(command.baseline)
            calls.append(_session_call("create_epochs", arguments))
            continue
        call = _preprocess_call(command)
        if not call:
            operation = PreprocessOperation(command.operation).value
            if command.notch_freq:
                operation += " with notch filtering"
            return f"Python export does not support the applied {operation} operation."
        calls.append(call)
    return ""


def _preprocess_call(command: PreprocessCommand) -> str:
    operation = PreprocessOperation(command.operation)
    if operation == PreprocessOperation.STANDARD:
        options = {
            "low_freq": command.low_freq,
            "high_freq": command.high_freq,
            "notch_freq": command.notch_freq,
            "rate": command.rate,
            "channels": command.channels,
            "normalization": command.method,
        }
        return _session_call(
            "standard_preprocess", {k: v for k, v in options.items() if v is not None}
        )
    if operation == PreprocessOperation.BANDPASS:
        args = {"low_freq": command.low_freq, "high_freq": command.high_freq}
        if command.notch_freq is not None:
            args["notch_freq"] = command.notch_freq
        return _session_call("filter", args)
    if operation == PreprocessOperation.NOTCH:
        return _session_call("notch", {"frequency": command.notch_freq})
    if operation == PreprocessOperation.RESAMPLE:
        return _session_call("resample", {"rate": command.rate})
    if operation == PreprocessOperation.NORMALIZE:
        return _session_call("normalize", {"method": command.method})
    if operation == PreprocessOperation.REREFERENCE:
        return _session_call(
            "rereference", {"reference": command.channels or command.method}
        )
    if operation in {
        PreprocessOperation.SELECT_CHANNELS,
        PreprocessOperation.CHANNEL_SELECTION,
    }:
        return _session_call("select_channels", {"channels": command.channels})
    return ""


def _validate_script_literal(value: Any) -> None:
    """Reject objects with custom repr and preserve native tuple and key types."""
    kind = type(value)
    if value is None or kind in {str, int, bool}:
        return
    if kind is float and math.isfinite(value):
        return
    if kind in {tuple, list}:
        for item in value:
            _validate_script_literal(item)
        return
    if kind is dict:
        for key, item in value.items():
            _validate_script_literal(key)
            _validate_script_literal(item)
        return
    raise ValueError("A setting is not a finite Python literal.")


def _session_call(method: str, arguments: dict[str, Any]) -> str:
    _validate_script_literal(arguments)
    fields = [f"{key}={value!r}" for key, value in arguments.items()]
    compact = f"session.{method}({', '.join(fields)})"
    if len(compact) <= 78:
        return compact
    return f"session.{method}(\n" + "".join(f"    {field},\n" for field in fields) + ")"


def _project_analysis(
    study: Study,
    state: ApplicationStateSnapshot,
    training_runtime: TrainingProjectionReadPort,
    calls: list[str],
    montage: EffectiveMontage | None,
    imported_bids: bool,
) -> str:
    if state.epoch.exists and any(row.is_raw() for row in study.loaded_data_list):
        commands = study.preprocessed_data_list[0].preprocess_commands
        if not any(isinstance(command, CreateEpochCommand) for command in commands):
            return "The epoch settings are unavailable for Python export."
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
        calls.append(_session_call("set_electrode_layout", layout))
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
        calls.append(_session_call("split_data", split))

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
            calls.append(_session_call("configure_training", current))
        if state.visualization.saliency_configured:
            calls.append(
                _session_call(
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

    round_calls = []
    round_args = []
    round_ids = set()
    for start in range(0, len(plans), width):
        group = plans[start : start + width]
        first = group[0]
        round_id = first.training_round_id
        if (
            not round_id
            or round_id in round_ids
            or any(
                plan.training_round_id != round_id
                or plan.dataset is not dataset
                or plan.model_holder is not first.model_holder
                or plan.option is not first.option
                or len(plan.get_plans()) != plan.option.repeat_num
                for plan, dataset in zip(group, context.datasets, strict=True)
            )
        ):
            return "The training rounds do not match the current dataset split."
        round_ids.add(round_id)
        args = _training_arguments(
            first.model_holder, training_option_snapshot(first.option)
        )
        if args is None:
            return "The current settings cannot replay the completed training run."
        round_args.append(args)
        round_calls.append(_session_call("train", args))
    blocker = _project_saliency(state, plans, width, round_calls, round_args[0])
    calls.extend(round_calls)
    if not blocker and current != round_args[-1]:
        calls.append(_session_call("configure_training", current))
    return blocker


def _saliency_arguments(configured: dict[str, Any]) -> dict[str, Any]:
    params = saliency_command_params_from_configured(configured)
    methods = params["methods"]
    arguments = {"methods": methods}
    # An explicitly empty profile preserves a manually selected recommended pair.
    default_profile = (
        "recommended" if tuple(methods) == RECOMMENDED_SALIENCY_METHODS else ""
    )
    profile = params.get("profile", "")
    if profile != default_profile:
        arguments["profile"] = profile
    overrides = {
        method: {
            key: value
            for key, value in params.get(method, {}).items()
            if DEFAULT_ADVANCED_SALIENCY_PARAMS.get(key) != value
        }
        for method in methods
    }
    if any(overrides.values()):
        arguments["method_params"] = {
            method: values for method, values in overrides.items() if values
        }
    return arguments


def _project_saliency(
    state: ApplicationStateSnapshot,
    plans: tuple[TrainingPlanHolder, ...],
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
    if (
        not view.saliency_params
        or len(view.saliency_coverage) != state.training.run_count
    ):
        return blocker
    latest = _saliency_arguments(view.saliency_params)
    reached: dict[str, set[tuple[int, int]]] = {}
    parameters: dict[str, dict[str, Any]] = {}
    eligible = set()
    for run in view.saliency_coverage:
        plan = plans[run.plan_index]
        record = plan.get_plans()[run.run_index]
        key = (run.plan_index, run.run_index)
        if any(method.available for method in run.methods) or (
            plan.get_saliency_evaluation_split(record) is not None
        ):
            eligible.add(key)
        for method in run.methods:
            if any(c.store_key is not None and not c.available for c in method.classes):
                return blocker
            if not method.available:
                continue
            if record.eval_record is None:
                return blocker
            effective = record.eval_record.saliency_method_parameters.get(method.method)
            if (
                not isinstance(effective, dict)
                or parameters.setdefault(method.method, effective) != effective
            ):
                return blocker
            reached.setdefault(method.method, set()).add(key)
    if not reached and status.phase == PostTrainingSaliencyPhase.IDLE:
        # A pre-training configuration has no saliency artifacts or completion event.
        if any(plan.saliency_params != view.saliency_params for plan in plans):
            return blocker
        round_calls[:1] = [
            _session_call("configure_training", first_training),
            _session_call("configure_saliency", latest),
            "session.start_training()",
        ]
        return ""
    selected = set(latest["methods"])
    if not selected.issubset(reached) or any(
        parameters[method] != view.saliency_params.get(method, {})
        for method in selected
    ):
        return blocker
    boundary: dict[str, int] = {}
    for method, runs in reached.items():
        rounds = max(index for index, _ in runs) // width + 1
        if method in selected and status.phase == PostTrainingSaliencyPhase.SUCCEEDED:
            rounds = len(round_calls)
        if runs != {key for key in eligible if key[0] < rounds * width}:
            return blocker
        boundary[method] = rounds
    last = max(boundary.values())
    if any(boundary[method] != last for method in selected) or any(
        plan.saliency_params != view.saliency_params for plan in plans[: last * width]
    ):
        return blocker
    if status.phase == PostTrainingSaliencyPhase.SUCCEEDED and (
        status.run != state.training.terminal_outcome.run
        or status.methods != tuple(latest["methods"])
    ):
        return blocker
    if status.phase == PostTrainingSaliencyPhase.IDLE and last == len(round_calls):
        return blocker

    # Recompute retained methods at the last training round for which their
    # artifacts exist. The last explicit selection must remain the active one.
    for rounds in sorted(set(boundary.values()), reverse=True):
        retained = [m for m in reached if m not in selected and boundary[m] == rounds]
        steps = []
        if retained:
            retained_params = {
                "methods": retained,
                **{m: parameters[m] for m in retained},
            }
            steps.append(
                _session_call("compute_saliency", _saliency_arguments(retained_params))
            )
        if rounds == last:
            steps.append(_session_call("compute_saliency", latest))
        round_calls[rounds:rounds] = steps
    return ""


def _split_arguments(spec: DatasetSplitSpecification) -> dict[str, Any]:
    # The same specification validator governs the desktop and script entry points.
    config = spec.to_config()
    args: dict[str, Any] = {
        "training_mode": config.train_type.value.lower().replace(" ", "_")
    }
    for name, rules in (
        ("test", config.test_splitter_list),
        ("validation", config.val_splitter_list),
    ):
        for rule in rules:
            args[f"{name}_by"] = rule.split_type.name.lower()
            if rule.split_unit is SplitUnit.RATIO:
                args[f"{name}_ratio"] = float(str(rule.value_var))
            elif rule.split_unit is SplitUnit.NUMBER:
                args[f"{name}_count"] = int(str(rule.value_var))
            elif rule.split_unit is SplitUnit.KFOLD:
                args[f"{name}_folds"] = int(str(rule.value_var))
            else:
                raise ValueError("Unknown split unit.")
    if spec.seed != DEFAULT_SPLIT_SEED:
        args["seed"] = spec.seed
    return args


def _training_arguments(
    model: ModelHolder | None,
    options: dict[str, Any],
) -> dict[str, Any] | None:
    args = {}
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
        if model.model_params_map:
            args["model_params"] = model.model_params_map
        if model.pretrained_weight_path:
            args["pretrained_weight_path"] = str(model.pretrained_weight_path)
    if not options:
        return args
    args.update(
        epochs=options["epoch"],
        batch_size=options["batch_size"],
        learning_rate=options["learning_rate"],
        optimizer=options["optimizer"],
        seed=options["seed"],
        device=options["device"],
        output_dir=options["output_dir"],
    )
    for key, default in (
        ("repeat", 1),
        ("evaluation_option", "Last Epoch"),
        ("optimizer_params", {}),
        ("class_weight_mode", "off"),
        ("custom_class_weights", {}),
        ("early_stopping_enabled", False),
        ("early_stopping_patience", 3),
        ("early_stopping_min_delta", 0.0),
    ):
        if options[key] != default:
            args[key] = options[key]
    if options["checkpoint_epoch"]:
        args["save_checkpoints_every"] = options["checkpoint_epoch"]
    return args
