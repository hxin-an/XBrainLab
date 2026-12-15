"""Start-training confirmation reads values from authoritative backend state."""

from typing import Any

import pytest

from XBrainLab.backend.application import CommandName
from XBrainLab.backend.study import Study
from XBrainLab.llm.agent.assembler import ContextAssembler, PromptToolPublication
from XBrainLab.llm.agent.confirmation import AgentConfirmationRequest
from XBrainLab.llm.agent.tool_attempt_coordinator import (
    ToolAttemptAction,
    ToolAttemptCoordinator,
    ToolAttemptRequest,
)
from XBrainLab.llm.agent.verifier import (
    VerificationLayer,
    add_start_training_confirmation_details,
)
from XBrainLab.llm.tools import tool_catalog
from XBrainLab.llm.tools.application_surface import (
    ToolAvailability,
    ToolAvailabilityContext,
)


class _ContextSource:
    def __init__(
        self, state: dict[str, Any], availability: ToolAvailability | None = None
    ) -> None:
        self.context = ToolAvailabilityContext(
            availability=availability
            or ToolAvailability(
                tool_name="start_training",
                enabled=True,
                command_name=CommandName.TRAIN.value,
                requires_confirmation=True,
            ),
            state=state,
            generation=17,
        )

    def get_context(self, tool_name: str) -> ToolAvailabilityContext:
        assert tool_name == self.context.availability.tool_name
        return self.context


def _training_state(*, output_dir: str, checkpoint_epoch: int) -> dict[str, Any]:
    return {
        "training": {
            "has_training_option": True,
            "training_option": {
                "output_dir": output_dir,
                "checkpoint_epoch": checkpoint_epoch,
            },
        }
    }


def test_start_training_confirmation_uses_authoritative_backend_values() -> None:
    output_dir = "/approved/training-output"
    state = _training_state(output_dir=output_dir, checkpoint_epoch=5)
    tool = tool_catalog()["start_training"]
    coordinator = ToolAttemptCoordinator(
        registry={tool.name: tool},
        verifier=VerificationLayer(tool_schemas={"start_training": tool.parameters}),
        context_source=_ContextSource(state),
    )
    decision = coordinator.evaluate(
        ToolAttemptRequest(
            command_name="start_training",
            params={
                "output_directory": "/model/invented-output",
                "checkpoint_policy": "Model-selected policy",
            },
            publication=PromptToolPublication(
                tool_names=frozenset({"start_training"}),
                backend_generation=17,
            ),
            latest_user_text="Start training.",
        )
    )
    assert decision.action is ToolAttemptAction.CONFIRMATION_REQUIRED
    verifier = VerificationLayer(
        tool_schemas={"start_training": tool_catalog()["start_training"].parameters}
    )
    assert verifier.verify_tool_call(("start_training", decision.params)).is_valid

    request = AgentConfirmationRequest.for_action(
        command_name="start_training",
        params=decision.params,
        action_label="Start Training",
        description="Start the training process.",
        destructive=False,
        publication_generation=17,
    )

    assert request.parameter_rows == (
        ("Checkpoint policy", "Every 5 epochs"),
        ("Output directory", output_dir),
    )
    assert "/model/invented-output" not in repr(request)
    assert "Model-selected policy" not in repr(request)


def test_start_training_confirmation_reports_disabled_checkpoints() -> None:
    params: dict[str, Any] = {}
    state = _training_state(output_dir="./output", checkpoint_epoch=0)

    add_start_training_confirmation_details(params, state=state)
    request = AgentConfirmationRequest.for_action(
        command_name="start_training",
        params=params,
        action_label="Start Training",
        description="Start the training process.",
        destructive=False,
        publication_generation=18,
    )

    assert request.parameter_rows == (
        ("Checkpoint policy", "Disabled"),
        ("Output directory", "./output"),
    )


@pytest.mark.parametrize(
    ("path", "text", "with_source"),
    [
        ("/approved/new output", "Use /approved/new output now", True),
        (r"C:\Data\New Output", r"Use `C:\DATA\New Output`", True),
        ("/approved", "Use /approved-extra", True),
        ("/invented", "Use the selected dataset", True),
        ("relative/output", "Use relative/output", True),
        ("/path/to/output", "Use /path/to/output", True),
        ("", "Configure training", True),
        pytest.param(
            "/approved/training-output",
            "Use /approved/training-output for training.",
            False,
            id="exact-user-path-without-source",
        ),
    ],
)
def test_training_wizard_rejects_supplied_output_directory(
    path: str, text: str, with_source: bool
) -> None:
    registry = tool_catalog()
    state: dict[str, Any] = {}
    if with_source:
        state["interpretation"] = {"source_path": "/invented", "source_kind": "folder"}
    coordinator = ToolAttemptCoordinator(
        registry=registry,
        verifier=VerificationLayer(
            tool_schemas={t.name: t.parameters for t in registry.values()}
        ),
        context_source=_ContextSource(
            state, ToolAvailability(tool_name="configure_training", enabled=True)
        ),
    )
    decision = coordinator.evaluate(
        ToolAttemptRequest(
            command_name="configure_training",
            params={"output_dir": path},
            publication=PromptToolPublication(
                tool_names=frozenset({"configure_training"}), backend_generation=17
            ),
            latest_user_text=text,
        )
    )
    assert decision.action is ToolAttemptAction.VERIFICATION_BLOCKED
    assert decision.result is not None
    assert "Unknown parameter" in decision.result.message
    assert decision.confirmation_kind is None


def test_retired_file_tools_fail_at_current_prompt_admission() -> None:
    registry = tool_catalog()
    assembler = ContextAssembler(registry, Study())
    assembler.build_system_prompt()
    coordinator = ToolAttemptCoordinator(
        registry=registry,
        verifier=VerificationLayer(
            tool_schemas={t.name: t.parameters for t in registry.values()}
        ),
        context_source=_ContextSource({}),
    )
    for name in (
        "list_files",
        "scan_source",
        "preview_interpretation",
        "save_interpretation_recipe",
        "reload_interpretation_recipe",
    ):
        decision = coordinator.evaluate(
            ToolAttemptRequest(
                command_name=name,
                params={
                    "directory": "/private",
                    "source_path": "/private",
                    "recipe_path": "/private",
                },
                publication=assembler.latest_tool_publication,
                latest_user_text="Use /private",
            )
        )
        assert decision.action is ToolAttemptAction.PUBLICATION_BLOCKED
        assert decision.result is not None
        assert decision.result.error_type == "tool_not_published"
