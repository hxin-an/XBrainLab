import pytest

from XBrainLab.ui.chat.controller import (
    ChatController,
    ChatMessageRole,
)


class TestChatController:
    @pytest.fixture
    def controller(self):
        return ChatController()

    def test_initial_state(self, controller):
        assert controller.messages == []
        assert controller.is_processing is False

    @pytest.mark.parametrize(
        ("append", "role", "wire_role", "text"),
        [
            (ChatController.add_user_message, ChatMessageRole.USER, "user", "Hello"),
            (
                ChatController.add_agent_message,
                ChatMessageRole.ASSISTANT,
                "assistant",
                "Hi there",
            ),
        ],
    )
    def test_append_publishes_one_typed_record(
        self, controller, append, role, wire_role, text
    ):
        added = []
        controller.message_record_added.connect(added.append)
        record = append(controller, text)

        assert controller.messages == [{"role": wire_role, "content": text}]
        assert added == [record]
        assert record.role is role
        assert record.content == text
