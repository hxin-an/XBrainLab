"""Typed persistence contract for the product chat transcript."""

from __future__ import annotations

import pytest

from XBrainLab.chat_contract import (
    CHAT_HISTORY_LIVE_WINDOW_ROWS,
    CHAT_HISTORY_SCHEMA_VERSION,
    MAX_CHAT_HISTORY_ROWS,
    MAX_CHAT_MESSAGE_CONTENT_LENGTH,
    MAX_CHAT_MESSAGE_ID_LENGTH,
    MAX_CHAT_PRESENTATION_ROWS_PER_TURN,
    MIN_CHAT_TURN_HISTORY_ROWS,
)
from XBrainLab.ui.chat.controller import (
    ChatController,
    ChatHistoryReplacement,
    ChatHistoryReplacementKind,
    ChatMessagePresentationKind,
    ChatMessageRecord,
    ChatMessageRole,
)


def test_shared_chat_capacity_policy_remains_product_bounded() -> None:
    assert MAX_CHAT_HISTORY_ROWS == 500
    assert CHAT_HISTORY_LIVE_WINDOW_ROWS == 100
    assert MAX_CHAT_PRESENTATION_ROWS_PER_TURN == 2
    assert MIN_CHAT_TURN_HISTORY_ROWS == 3
    assert MAX_CHAT_MESSAGE_CONTENT_LENGTH == 16_384
    assert MAX_CHAT_MESSAGE_ID_LENGTH == 128


def test_history_replacement_rejects_duplicate_message_ids() -> None:
    controller = ChatController()
    record = controller.add_user_message("Keep one immutable row.")

    with pytest.raises(ValueError, match="message ids must be unique"):
        ChatHistoryReplacement(
            kind=ChatHistoryReplacementKind.RESTORE,
            records=(record, record),
        )


def test_reentrant_additions_publish_after_snapshot_in_fifo_order() -> None:
    controller = ChatController()
    record = controller.add_user_message("Restored row.")
    events: list[tuple[str, tuple[str, ...]]] = []

    def append_during_replacement(_replacement: ChatHistoryReplacement) -> None:
        with pytest.raises(RuntimeError, match="cannot be nested"):
            controller.clear_conversation()
        controller.add_agent_message("A")

    def observe_snapshot(replacement: ChatHistoryReplacement) -> None:
        events.append(("snapshot", tuple(row.content for row in replacement.records)))

    def observe_added(added: ChatMessageRecord) -> None:
        events.append(("added", (added.content,)))
        if added.content == "A":
            with pytest.raises(RuntimeError, match="cannot be nested"):
                controller.restore_history([])
            controller.add_agent_message("B")

    controller.history_replaced.connect(append_during_replacement)
    controller.history_replaced.connect(observe_snapshot)
    controller.message_record_added.connect(observe_added)

    assert controller.restore_history([record.to_history_dict()]) == 1

    assert events == [
        ("snapshot", ("Restored row.",)),
        ("added", ("A",)),
        ("added", ("B",)),
    ]
    assert [row.content for row in controller.get_typed_history()] == [
        "Restored row.",
        "A",
        "B",
    ]


def test_typed_history_round_trip_keeps_only_transcript_fields() -> None:
    controller = ChatController()
    controller.add_user_message("Inspect the current workflow.")
    controller.add_agent_message(
        "The workflow needs attention.",
        presentation_kind=ChatMessagePresentationKind.ATTENTION,
    )

    stored = controller.get_history()

    assert stored[-1] == {
        "schema_version": CHAT_HISTORY_SCHEMA_VERSION,
        "role": "assistant",
        "content": "The workflow needs attention.",
        "presentation_kind": "attention",
        "message_id": stored[-1]["message_id"],
    }
    assert not {"actions", "action_state", "presentation_id"} & stored[-1].keys()

    restored = ChatController()
    assert restored.restore_history(stored) == 2
    assert restored.get_history() == stored


def test_restore_ignores_retired_action_payload_fields() -> None:
    record = {
        "schema_version": CHAT_HISTORY_SCHEMA_VERSION,
        "role": "assistant",
        "content": "Plain transcript copy.",
        "presentation_kind": "assistant",
        "message_id": "message-1",
        "presentation_id": "legacy-presentation",
        "actions": [{"kind": "open_panel", "label": "Open Dataset"}],
        "action_state": "active",
    }
    controller = ChatController()

    assert controller.restore_history([record]) == 1
    restored = controller.get_history()[0]
    assert restored["content"] == "Plain transcript copy."
    assert not {"actions", "action_state", "presentation_id"} & restored.keys()


@pytest.mark.parametrize(
    "value",
    [
        None,
        "not-a-record",
        {"role": "assistant"},
        {
            "schema_version": CHAT_HISTORY_SCHEMA_VERSION + 1,
            "role": "assistant",
            "content": "Wrong schema.",
            "message_id": "message-1",
        },
        {
            "schema_version": CHAT_HISTORY_SCHEMA_VERSION,
            "role": "user",
            "content": "Wrong kind.",
            "presentation_kind": "assistant",
            "message_id": "message-1",
        },
    ],
)
def test_restore_rejects_malformed_current_rows_atomically(value: object) -> None:
    controller = ChatController()
    controller.add_user_message("Existing row.")
    before = controller.get_history()

    assert controller.restore_history([value]) == 0
    assert controller.get_history() == before


def test_legacy_role_and_content_rows_restore_with_safe_default_kind() -> None:
    controller = ChatController()

    assert (
        controller.restore_history(
            [
                {"role": "user", "content": "Legacy user."},
                {"role": "assistant", "content": "Legacy assistant."},
            ]
        )
        == 2
    )

    records = controller.get_typed_history()
    assert records[0].presentation_kind is ChatMessagePresentationKind.USER
    assert records[1].presentation_kind is ChatMessagePresentationKind.ASSISTANT
    assert all(record.message_id for record in records)


def test_record_contract_rejects_role_presentation_mismatch() -> None:
    with pytest.raises(ValueError, match="User messages require"):
        ChatMessageRecord(
            role=ChatMessageRole.USER,
            content="Invalid.",
            presentation_kind=ChatMessagePresentationKind.ASSISTANT,
            message_id="message-1",
        )
    with pytest.raises(ValueError, match="Assistant messages cannot"):
        ChatMessageRecord(
            role=ChatMessageRole.ASSISTANT,
            content="Invalid.",
            presentation_kind=ChatMessagePresentationKind.USER,
            message_id="message-2",
        )


def test_exact_string_capacity_round_trips_and_overflow_fails() -> None:
    record = ChatMessageRecord(
        role=ChatMessageRole.ASSISTANT,
        content="c" * MAX_CHAT_MESSAGE_CONTENT_LENGTH,
        presentation_kind=ChatMessagePresentationKind.ASSISTANT,
        message_id="m" * MAX_CHAT_MESSAGE_ID_LENGTH,
    )
    assert ChatMessageRecord.from_history_value(record.to_history_dict()) == record

    with pytest.raises(ValueError, match=r"maximum|at most"):
        ChatMessageRecord(
            role=ChatMessageRole.ASSISTANT,
            content="c" * (MAX_CHAT_MESSAGE_CONTENT_LENGTH + 1),
            presentation_kind=ChatMessagePresentationKind.ASSISTANT,
            message_id="message-1",
        )


def test_append_is_atomic_when_message_id_is_duplicated() -> None:
    controller = ChatController()
    record = controller.add_user_message("First row.")
    before = controller.get_history()

    with pytest.raises(ValueError, match="message ids must be unique"):
        controller._append_record_transaction(record)
    assert controller.get_history() == before


def test_prepare_for_turn_prunes_to_live_window_and_preserves_order() -> None:
    controller = ChatController()
    for index in range(MAX_CHAT_HISTORY_ROWS - MIN_CHAT_TURN_HISTORY_ROWS + 1):
        controller.add_user_message(f"row-{index}")

    pruned = controller.prepare_for_turn()

    assert pruned > 0
    records = controller.get_typed_history()
    assert len(records) <= CHAT_HISTORY_LIVE_WINDOW_ROWS
    assert [record.content for record in records] == sorted(
        (record.content for record in records),
        key=lambda value: int(value.split("-")[1]),
    )


def test_prepared_turn_reserves_capacity_before_reentrant_signal():
    controller = ChatController()
    controller.prepare_for_turn()
    controller.add_user_message("One admitted turn.")
    observed = []

    def append_response(record):
        observed.append(record.content)
        if len(observed) == 1:
            controller.add_agent_message("Second assistant row.")
        elif len(observed) == 2:
            with pytest.raises(ValueError, match="at most"):
                controller.add_agent_message("Third assistant row.")

    controller.message_record_added.connect(append_response)
    controller.add_agent_message("First assistant row.")
    assert observed == ["First assistant row.", "Second assistant row."]


def test_clear_publishes_typed_empty_replacement(qtbot) -> None:
    controller = ChatController()
    controller.add_user_message("Clear me.")
    assert len(controller.messages) == 1
    replacements: list[ChatHistoryReplacement] = []
    controller.history_replaced.connect(replacements.append)

    controller.clear_conversation()

    assert replacements == [
        ChatHistoryReplacement(kind=ChatHistoryReplacementKind.CLEAR, records=())
    ]
    assert controller.get_history() == controller.messages == []
    assert replacements[0].kind is ChatHistoryReplacementKind.CLEAR


def test_processing_state_remains_a_typed_ui_signal() -> None:
    controller = ChatController()
    states: list[bool] = []
    controller.processing_state_changed.connect(states.append)

    controller.set_processing(True)
    assert controller.is_processing is states[-1] is True
    controller.set_processing(False)
    assert controller.is_processing is states[-1] is False
    assert states == [True, False]


def test_rejected_append_preserves_history_and_reserved_turn_capacity(monkeypatch):
    from types import SimpleNamespace

    controller = ChatController()
    controller.prepare_for_turn()
    user = controller.add_user_message("Keep this admitted turn.")
    added = []
    controller.message_record_added.connect(added.append)
    before = controller.get_history()
    with monkeypatch.context() as scoped:
        scoped.setattr(
            "XBrainLab.ui.chat.controller.uuid4",
            lambda: SimpleNamespace(hex=user.message_id),
        )
        with pytest.raises(ValueError, match="message ids must be unique"):
            controller.add_agent_message("Must not appear.")
    assert controller.get_history() == before
    assert controller.messages == [{"role": "user", "content": user.content}]
    assert added == []
    controller.add_agent_message("First valid response.")
    controller.add_agent_message("Second valid response.")
    with pytest.raises(ValueError, match="at most"):
        controller.add_agent_message("Exceeds the turn allowance.")
    assert [record.content for record in added] == [
        "First valid response.",
        "Second valid response.",
    ]


def test_message_projection_cannot_mutate_canonical_history():
    controller = ChatController()
    record = controller.add_user_message("Original content.")
    messages = controller.messages
    messages[0]["content"] = "Changed outside the history owner."
    messages.clear()
    assert controller.get_typed_history() == (record,)
    assert controller.messages == [{"role": "user", "content": record.content}]
