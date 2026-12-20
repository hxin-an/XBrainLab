"""Target Assistant application-surface ownership and failure contracts."""

from dataclasses import replace
from pathlib import Path

import mne
import numpy as np
import pytest

from tests.unit.llm.examples import EXPECTED_CONTROLLER_TOOL_NAMES
from XBrainLab.backend.application import (
    CommandName,
    QueryStateCommand,
    get_application_service,
)
from XBrainLab.backend.application.state import ApplicationStateSnapshot
from XBrainLab.backend.application.view_publication import ApplicationViewPublication
from XBrainLab.backend.dataset.recording import Raw
from XBrainLab.backend.study import Study
from XBrainLab.llm.action_contracts import (
    AGENT_ACTION_CONTRACTS,
    AgentExecutionKind,
)
from XBrainLab.llm.agent.tool_feedback import summarize_tool_result
from XBrainLab.llm.tools import tool_catalog
from XBrainLab.llm.tools.application_surface import (
    APPLICATION_COMMAND_TOOLS,
    TOOL_TO_COMMAND,
    UI_REQUEST_TOOLS,
    ToolAvailability,
    ToolAvailabilityContext,
    _command_for_tool,
    build_agent_tool_policy,
    checked_application_result,
    execute_application_tool_command,
    get_application_context,
)
from XBrainLab.llm.tools.result_contract import ToolCommandResult


def test_registry_is_the_complete_runtime_and_prompt_boundary() -> None:
    expected = frozenset(EXPECTED_CONTROLLER_TOOL_NAMES)

    assert AGENT_ACTION_CONTRACTS.tool_names() == expected
    assert {tool.name for tool in tool_catalog().values()} == expected
    assert expected == APPLICATION_COMMAND_TOOLS | UI_REQUEST_TOOLS
    assert frozenset() == APPLICATION_COMMAND_TOOLS & UI_REQUEST_TOOLS


def test_tool_to_command_projection_matches_approved_owners() -> None:
    assert TOOL_TO_COMMAND == {
        "import_eeg_data": CommandName.SCAN_SOURCE,
        "select_channels": CommandName.PREPROCESS,
        "set_montage": CommandName.APPLY_MONTAGE,
        "create_epochs": CommandName.CREATE_EPOCH,
        "configure_dataset_split": CommandName.CONFIGURE_DATASET_SPLIT,
        "select_model": CommandName.CONFIGURE_TRAINING,
        "configure_training": CommandName.CONFIGURE_TRAINING,
        "compute_saliency": CommandName.SALIENCY,
        "apply_bandpass_filter": CommandName.PREPROCESS,
        "apply_notch_filter": CommandName.PREPROCESS,
        "resample_data": CommandName.PREPROCESS,
        "set_reference": CommandName.PREPROCESS,
        "normalize_data": CommandName.PREPROCESS,
        "start_training": CommandName.TRAIN,
        "stop_training": CommandName.STOP_TRAINING,
        "reset_preprocessing": CommandName.RESET_PREPROCESS,
        "clear_training_history": CommandName.CLEAR_TRAINING_HISTORY,
    }


@pytest.mark.parametrize(
    ("tool_name", "params", "command_name"),
    (
        (
            "apply_bandpass_filter",
            {"low_freq": 4, "high_freq": 38},
            CommandName.PREPROCESS,
        ),
        ("apply_notch_filter", {"freq": 60}, CommandName.PREPROCESS),
        ("resample_data", {"rate": 128}, CommandName.PREPROCESS),
        ("set_reference", {"method": "average"}, CommandName.PREPROCESS),
        ("normalize_data", {"method": "z-score"}, CommandName.PREPROCESS),
        ("start_training", {}, CommandName.TRAIN),
        ("stop_training", {}, CommandName.STOP_TRAINING),
        ("reset_preprocessing", {}, CommandName.RESET_PREPROCESS),
        ("clear_training_history", {}, CommandName.CLEAR_TRAINING_HISTORY),
    ),
)
def test_application_command_builders_match_declared_owner(
    tool_name: str,
    params: dict[str, object],
    command_name: CommandName,
) -> None:
    contract = next(
        item
        for item in AGENT_ACTION_CONTRACTS.contracts
        if item.canonical_tool == tool_name
    )
    assert contract.execution_kind is AgentExecutionKind.APPLICATION_COMMAND
    assert contract.capability_command is command_name

    command = _command_for_tool(tool_name, params)
    assert command is not None, (
        f"{tool_name} did not build its declared application command"
    )
    assert command.name is command_name


@pytest.mark.parametrize(
    "tool_name",
    (
        "import_eeg_data",
        "select_channels",
        "set_montage",
        "create_epochs",
        "configure_dataset_split",
        "select_model",
        "configure_training",
        "compute_saliency",
        "switch_panel",
    ),
)
def test_ui_request_tools_never_build_application_commands(tool_name: str) -> None:
    assert _command_for_tool(tool_name, {}) is None
    assert execute_application_tool_command(Study(), tool_name, {}) is None


def test_application_command_without_runtime_fails_closed() -> None:
    result = execute_application_tool_command(
        object(),
        "apply_bandpass_filter",
        {"low_freq": 4, "high_freq": 38},
    )

    assert isinstance(result, ToolCommandResult)
    assert result.ok is False
    assert result.error_type == "contract"
    assert result.error_code == "application_tool_runtime_required"


def test_missing_input_uses_the_same_publication_for_policy_and_state() -> None:
    publication = get_application_service(Study()).get_view_publication()

    class SingleReadRuntime:
        remaining = iter([publication])

        def get_view_publication(self):
            return next(self.remaining)

        def execute(self, command):
            raise AssertionError(command)

    result = execute_application_tool_command(
        object(), "resample_data", {}, runtime=SingleReadRuntime()
    )
    assert isinstance(result, ToolCommandResult)
    assert not result.ok
    assert result.state == publication.state.to_dict()
    assert result.capability and not result.capability["enabled"]


def test_direct_preprocess_uses_backend_precondition_on_empty_study() -> None:
    result = execute_application_tool_command(
        Study(),
        "apply_bandpass_filter",
        {"low_freq": 4, "high_freq": 38},
    )

    assert isinstance(result, ToolCommandResult)
    assert result.ok is False
    assert result.error_type == "precondition"
    assert "Load raw data" in result.message


def test_assistant_bandpass_nyquist_rejection_explains_the_safe_cutoff() -> None:
    study = Study()
    study.set_loaded_data_list(
        [
            Raw(
                str(Path("assistant-low-rate.fif")),
                mne.io.RawArray(
                    np.zeros((1, 500)),
                    mne.create_info(["Cz"], sfreq=100.0, ch_types="eeg"),
                    verbose="ERROR",
                ),
            )
        ],
        force_update=True,
    )

    result = execute_application_tool_command(
        study,
        "apply_bandpass_filter",
        {"low_freq": 1.0, "high_freq": 100.0},
    )

    assert isinstance(result, ToolCommandResult)
    assert not result.ok
    assert result.error_type == "precondition"
    assert result.diagnostics["code"] == "bandpass_high_frequency_at_or_above_nyquist"
    summary = summarize_tool_result("apply_bandpass_filter", False, result)
    assert "100 Hz" in summary
    assert "Nyquist limit 50 Hz" in summary
    assert "status bar" not in summary.lower()
    assert "try again" not in summary.lower()


def test_start_training_preserves_backend_confirmation_boundary() -> None:
    result = execute_application_tool_command(Study(), "start_training", {})

    assert isinstance(result, ToolCommandResult)
    assert result.ok is False
    assert result.error_type == "precondition"
    assert "Save a valid data splitting specification" in result.message


def test_stale_publication_exposes_only_navigation() -> None:
    state = ApplicationStateSnapshot.empty()
    publication = ApplicationViewPublication(
        generation=12,
        state=state,
        capabilities=get_application_service(Study())
        .get_view_publication()
        .capabilities,
        verified=True,
        stale=True,
        refresh_error="Traceback: /private/runtime.py SECRET_TOKEN_123",
    )

    policy = build_agent_tool_policy(Study(), publication=publication)

    assert policy["switch_panel"].enabled is True
    for tool_name, availability in policy.items():
        if tool_name == "switch_panel":
            continue
        assert availability.enabled is False
        serialized = str(availability.to_dict())
        assert "Traceback" not in serialized
        assert "/private/runtime.py" not in serialized
        assert "SECRET_TOKEN_123" not in serialized


def test_target_policy_is_derived_from_one_publication_generation() -> None:
    study = Study()
    service = get_application_service(study)
    publication = service.get_view_publication()
    newer = replace(publication, generation=publication.generation + 1)

    class _Runtime:
        @staticmethod
        def get_view_publication():
            return newer

        @staticmethod
        def execute(command):
            raise AssertionError(command)

    policy = build_agent_tool_policy(study, publication=newer)
    context = get_application_context(object(), "switch_panel", runtime=_Runtime())

    assert set(policy) == AGENT_ACTION_CONTRACTS.tool_names()
    assert context is not None, (
        "switch_panel did not receive the supplied publication context"
    )
    assert context.generation == newer.generation
    assert context.availability.tool_name == "switch_panel"
    assert context.availability.enabled is True
    assert context.state == newer.state.to_dict()


@pytest.mark.parametrize("result_owns_fields", [False, True])
def test_normalization_preserves_complete_typed_result_without_rewriting_fields(
    result_owns_fields: bool,
) -> None:
    context_state = {"pipeline_stage": "data_loaded"}
    availability = ToolAvailability(
        tool_name="resample_data", enabled=True, command_name="preprocess"
    )
    raw = ToolCommandResult(
        ok=True,
        tool_name="resample_data",
        message="Resampled data.",
        raw_result={"payload_type": "preprocess"},
        command_name="reported_command" if result_owns_fields else None,
        state={"pipeline_stage": "preprocessed"} if result_owns_fields else None,
        capability={"enabled": False} if result_owns_fields else None,
        diagnostics={"origin": "result"} if result_owns_fields else {},
        changed_state={"preprocessed_changed": True},
    )

    result = checked_application_result(
        "resample_data", raw, ToolAvailabilityContext(availability, context_state, 7)
    )

    assert result is raw
    assert result.command_name == ("reported_command" if result_owns_fields else None)
    assert result.state == (
        {"pipeline_stage": "preprocessed"} if result_owns_fields else None
    )
    assert result.capability == ({"enabled": False} if result_owns_fields else None)
    assert result.diagnostics == ({"origin": "result"} if result_owns_fields else {})
    assert result.raw_result == {"payload_type": "preprocess"}
    assert result.changed_state == {"preprocessed_changed": True}


def test_normalization_rejects_unadapted_backend_command_result() -> None:
    raw = get_application_service(Study()).execute(QueryStateCommand())
    assert raw.ok is True

    context = ToolAvailabilityContext(
        ToolAvailability("resample_data", enabled=True, command_name="preprocess"),
        state={"state_reliable": True},
        generation=7,
    )
    result = checked_application_result("resample_data", raw, context)

    assert isinstance(result, ToolCommandResult)
    assert result.ok is False
    assert result.error_type == "contract"
    assert result.recoverable is False
    assert result.message == "The assistant tool returned an invalid result contract."
    assert result.state == {"state_reliable": True}
    assert raw.ok is True
