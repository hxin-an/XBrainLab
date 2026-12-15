"""Card rendering tests; structured stress values are not tool-admission evidence."""

from __future__ import annotations

import re

import pytest
from PyQt6.QtCore import QPoint, QRect, Qt
from PyQt6.QtWidgets import QBoxLayout, QLabel

from tests.unit.ui.chat.support import saliency_request
from XBrainLab.llm.agent.confirmation import (
    AgentConfirmationRequest,
    AgentConfirmationRisk,
)
from XBrainLab.ui.chat.action_card import AssistantConfirmationCard


def _visible_labels(card):
    return [label.text() for label in card.findChildren(QLabel) if label.isVisible()]


def _visible_text(text: str) -> str:
    return text.replace("\u200b", "")


def _show_card(
    card: AssistantConfirmationCard,
    qtbot,
    request: AgentConfirmationRequest,
    *,
    width: int,
) -> None:
    card.setFixedWidth(width)
    card.present(request)
    card.show()
    card.adjustSize()
    qtbot.wait(20)


def _row_by_label(card: AssistantConfirmationCard, label: str):
    return next(
        row for row in card.proposal_rows if _visible_text(row.label.text()) == label
    )


def test_compact_actions_share_a_row_when_their_measured_widths_fit(
    confirmation_card,
    qtbot,
) -> None:
    request = saliency_request(
        params={"batch_size": 16},
        label="Apply reviewed settings",
        description="Use the reviewed training configuration.",
        generation=7,
    )
    confirmation_card.present(request)
    confirmation_card.ensurePolished()
    layout = confirmation_card.layout()
    assert layout is not None
    card_margins = layout.contentsMargins()
    button_margins = confirmation_card.button_layout.contentsMargins()
    measured_width = (
        card_margins.left()
        + card_margins.right()
        + button_margins.left()
        + button_margins.right()
        + confirmation_card.primary_button.sizeHint().width()
        + confirmation_card.secondary_button.sizeHint().width()
        + confirmation_card.button_layout.spacing()
    )

    confirmation_card.setFixedWidth(measured_width)
    confirmation_card.show()
    qtbot.wait(20)

    assert (
        confirmation_card.button_layout.direction() == QBoxLayout.Direction.LeftToRight
    )


@pytest.fixture
def confirmation_card(qtbot) -> AssistantConfirmationCard:
    card = AssistantConfirmationCard()
    qtbot.addWidget(card)
    return card


@pytest.mark.parametrize("width", [320, 420, 760])
def test_action_details_use_human_labels_and_structured_values_at_target_widths(
    confirmation_card,
    qtbot,
    width: int,
) -> None:
    request = saliency_request(
        params={
            "evaluation_option": "val_auc",
            "optimizer_settings": {
                "amsgrad": False,
                "beta_1": 0.9,
            },
            "recording_selection_strategy_for_cross_session_validation": (
                "prefer_subject_balanced_recordings"
            ),
            "save_checkpoints_every": 5,
        },
        label=(
            "Apply the complete reviewed training configuration and checkpoint policy"
        ),
        description="Use the reviewed settings for the next training run.",
        generation=8,
    )

    _show_card(confirmation_card, qtbot, request, width=width)

    card = confirmation_card
    assert card.impact_label.isHidden()

    labels = [_visible_text(row.label.text()) for row in card.proposal_rows]
    assert labels == [
        "Model selection",
        "Optimizer settings",
        "Recording selection strategy for cross session validation",
        "Checkpoint interval",
    ]
    assert all("_" not in label for label in labels)

    evaluation = _row_by_label(card, "Model selection")
    assert _visible_text(evaluation.proposed_value.text()) == "Validation AUC"

    optimizer = _row_by_label(card, "Optimizer settings")
    optimizer_text = _visible_text(optimizer.proposed_value.text())
    assert optimizer_text == "AMSGrad: No\nBeta 1: 0.9"
    assert not re.search(r"[{}\[\]\"]", optimizer_text)
    assert optimizer.proposed_value.accessibleDescription() == optimizer_text

    for row in card.proposal_rows:
        assert row.width() <= card.contentsRect().width()
        assert row.label.wordWrap()
        value_label = row.proposed_value
        for segment in re.split(r"[\s\u200b]+", value_label.text()):
            assert (
                value_label.fontMetrics().horizontalAdvance(segment)
                <= value_label.contentsRect().width()
            )


@pytest.mark.parametrize("width", [320, 420, 760])
def test_large_action_details_delegate_vertical_scroll_and_keep_every_value(
    confirmation_card,
    qtbot,
    width: int,
) -> None:
    params = {
        f"training_parameter_{index:02d}": (
            f"subject_balanced_value_{index:02d}_" + ("W" * 80)
        )
        for index in range(14)
    }
    request = saliency_request(
        params=params,
        label="Apply reviewed settings",
        description="Review every setting before applying the configuration.",
        generation=11,
    )

    _show_card(confirmation_card, qtbot, request, width=width)

    card = confirmation_card
    assert [
        row.proposed_value.accessibleDescription() for row in card.proposal_rows
    ] == list(params.values())
    for row in card.proposal_rows:
        for label in (row.label, row.proposed_value):
            assert label.isVisible() and label.text()
            needed = label.fontMetrics().boundingRect(
                QRect(0, 0, max(label.contentsRect().width(), 1), 10_000),
                int(
                    Qt.AlignmentFlag.AlignLeft
                    | Qt.AlignmentFlag.AlignTop
                    | Qt.TextFlag.TextWordWrap
                ),
                label.text(),
            )
            assert needed.height() <= label.contentsRect().height() + 3
    assert card.primary_button.text() == "Compute saliency"
    assert card.secondary_button.text() == "Cancel"

    last_row = card.proposal_rows[-1]
    bottom = last_row.mapTo(card, last_row.rect().bottomRight())
    assert card.contentsRect().contains(bottom)
    assert bottom.y() < card.primary_button.mapTo(card, QPoint()).y()


@pytest.mark.parametrize("width", [320, 420, 760])
def test_confirmation_buttons_use_compact_complete_labels_without_overflow(
    confirmation_card,
    qtbot,
    width: int,
) -> None:
    request = saliency_request(
        params={"batch_size": 16},
        label=("Apply every reviewed training parameter and checkpoint setting now"),
        description="Use the reviewed training configuration.",
        generation=4,
    )

    _show_card(confirmation_card, qtbot, request, width=width)

    card = confirmation_card
    assert card.primary_button.text() == "Compute saliency"
    assert card.secondary_button.text() == "Cancel"
    for button in (card.secondary_button, card.primary_button):
        assert button.accessibleName() == button.text()
        assert (
            button.fontMetrics().horizontalAdvance(button.text()) + 24
            <= button.contentsRect().width()
        )
        assert button.mapTo(card, QPoint(0, 0)).x() >= 0
        assert button.mapTo(card, button.rect().bottomRight()).x() < card.width()


@pytest.mark.parametrize("width", [320, 420, 760])
def test_high_risk_confirmation_stays_explicit_and_emits_the_exact_request(
    confirmation_card,
    qtbot,
    width: int,
) -> None:
    request = AgentConfirmationRequest.for_action(
        command_name="reset_preprocessing",
        params={},
        action_label=("Reset preprocessing while keeping the loaded EEG dataset"),
        description="This restores the current workflow to raw loaded data.",
        destructive=True,
        publication_generation=12,
    )
    decisions: list[tuple[AgentConfirmationRequest, bool]] = []
    confirmation_card.decision_requested.connect(
        lambda pending, approved: decisions.append((pending, approved))
    )

    _show_card(confirmation_card, qtbot, request, width=width)

    card = confirmation_card
    assert card.title_label.text() == request.action_label
    assert card.secondary_button.text() == "Cancel"
    assert card.primary_button.text() == "Reset preprocessing"
    assert card.impact_label.isVisibleTo(card)
    assert "Keeps the original recordings" in card.impact_label.text()
    assert card.property("destructive") is True

    card.primary_button.click()

    assert decisions == [(request, True)]
    assert card.primary_button.isEnabled() is False
    assert card.secondary_button.isEnabled() is False
    assert card.primary_button.text() == "Working..."
    assert card.primary_button.accessibleName() == "Working..."


def _training_request(warning: str | None = None) -> AgentConfirmationRequest:
    return AgentConfirmationRequest.for_action(
        command_name="start_training",
        params={"output_directory": "D:/output", "checkpoint_policy": "Every 5 epochs"},
        action_label="Start training",
        description=warning or "Run the reviewed training configuration.",
        confirmation_kind="resource_preflight" if warning else None,
        destructive=False,
        publication_generation=21,
        risk=AgentConfirmationRisk.from_policy(
            command_name="start_training",
            destructive=False,
            high_impact=False,
            long_running=True,
            decision_boundary="long_running",
        ),
    )


@pytest.mark.parametrize("width", [300, 520])
def test_start_training_renders_compact_long_running_confirmation(
    confirmation_card,
    qtbot,
    width: int,
) -> None:
    request = _training_request()
    _show_card(confirmation_card, qtbot, request, width=width)

    card = confirmation_card
    assert _visible_labels(card) == ["Start training"]
    assert card.property("riskLongRunning") is True
    assert card.property("decisionBoundary") == "long_running"
    assert card.primary_button.text() == "Start training"
    assert card.secondary_button.text() == "Cancel"
    for widget in (card.title_label, card.primary_button):
        assert widget.mapTo(card, QPoint(0, 0)).x() >= 0
        assert widget.mapTo(card, widget.rect().bottomRight()).x() < card.width()


@pytest.mark.parametrize("width", [300, 420, 760])
def test_filter_card_shows_cutoffs_in_order_without_changing_request(
    confirmation_card, qtbot, width
):
    request = AgentConfirmationRequest.for_action(
        command_name="apply_bandpass_filter",
        params={"high_freq": 40, "low_freq": 0.5},
        action_label="Apply bandpass filter",
        description="Apply only a single bandpass filter to the data.",
        destructive=False,
        publication_generation=5,
    )
    card = confirmation_card
    _show_card(card, qtbot, request, width=width)
    assert [
        (row.label.text(), row.proposed_value.text()) for row in card.proposal_rows
    ] == [("Low cutoff", "0.5 Hz"), ("High cutoff", "40 Hz")]
    for row in card.proposal_rows:
        assert row.label.geometry().right() < row.proposed_value.geometry().left()
        assert row.proposed_value.alignment() & Qt.AlignmentFlag.AlignRight
    assert set(_visible_labels(card)) == {
        "Apply bandpass filter",
        "Low cutoff",
        "High cutoff",
        "0.5 Hz",
        "40 Hz",
    }
    assert card.primary_button.text() == "Apply filter"
    decisions = []
    card.decision_requested.connect(
        lambda pending, approved: decisions.append((pending, approved))
    )
    card.primary_button.click()
    assert decisions == [(request, True)]
    card.set_submitting(False)
    assert card.primary_button.text() == "Apply filter"


def test_clear_history_consequence_is_removed_when_an_ordinary_card_replaces_it(
    confirmation_card,
    qtbot,
):
    card = confirmation_card
    request = AgentConfirmationRequest.for_action(
        command_name="clear_training_history",
        params={},
        action_label="Clear training history",
        description="Clear history.",
        destructive=True,
        publication_generation=4,
    )
    _show_card(card, qtbot, request, width=320)
    assert _visible_labels(card) == [
        "Clear training history",
        "Removes all training plans and runs from this study.",
    ]
    assert card.primary_button.text() == "Clear history"
    card.present(
        AgentConfirmationRequest.for_action(
            command_name="import_eeg_data",
            params={},
            action_label="Import EEG data",
            description="Open the import wizard.",
            destructive=False,
            publication_generation=4,
        )
    )
    assert _visible_labels(card) == ["Import EEG data"]
    assert card.primary_button.text() == "Import EEG data"
    assert not card.property("destructive")


def test_training_resource_warning_keeps_specific_reason(confirmation_card, qtbot):
    warning = "Estimated training memory exceeds available GPU memory."
    request = _training_request(warning)
    _show_card(confirmation_card, qtbot, request, width=320)
    assert _visible_labels(confirmation_card) == ["Start training", warning]


@pytest.mark.parametrize(
    ("command", "params", "label", "value"),
    [
        ("apply_notch_filter", {"freq": 50}, "Frequency", "50 Hz"),
        ("resample_data", {"rate": 128}, "Sampling rate", "128 Hz"),
        ("set_reference", {"method": "average"}, "Method", "Average"),
        ("set_reference", {"method": "Average"}, "Channel", "Average"),
        ("set_reference", {"method": "ref_m1"}, "Channel", "ref_m1"),
        ("set_reference", {"method": "false"}, "Channel", "false"),
    ],
)
def test_single_parameter_shows_units_and_preserves_channel_identity(
    confirmation_card, qtbot, command, params, label, value
):
    request = AgentConfirmationRequest.for_action(
        command_name=command,
        params=params,
        action_label="Preprocess",
        description="Apply the requested operation.",
        destructive=False,
        publication_generation=1,
    )
    _show_card(confirmation_card, qtbot, request, width=320)
    (row,) = confirmation_card.proposal_rows
    assert (row.label.text(), row.proposed_value.text()) == (label, value)


def test_navigation_card_after_first_layout_uses_display_names(
    confirmation_card, qtbot
):
    card = confirmation_card
    request = AgentConfirmationRequest.for_action(
        command_name="switch_panel",
        params={"panel_name": "visualization", "view_mode": "3d_plot"},
        action_label="Open workspace panel",
        description="Switch the main window view.",
        destructive=False,
        publication_generation=1,
    )
    card.setFixedWidth(420)
    card.present(request)
    card.show()
    card.adjustSize()
    # Values must already be aligned on first paint, before deferred layout.
    assert [
        (row.label.text(), row.proposed_value.accessibleDescription())
        for row in card.proposal_rows
    ] == [("Panel", "Visualization"), ("View", "3D Plot")]
    for width in (420, 320, 520):
        card.setFixedWidth(width)
        for row in card.proposal_rows:
            assert row.label.geometry().right() < row.proposed_value.geometry().left()
            assert abs(row.proposed_value.geometry().right() - row.width()) <= 2
        qtbot.wait(10)
        button_right = card.primary_button.mapTo(
            card, card.primary_button.rect().topRight()
        ).x()
        for row in card.proposal_rows:
            value = row.proposed_value
            assert (
                abs(value.mapTo(card, value.rect().topRight()).x() - button_right) <= 2
            )
