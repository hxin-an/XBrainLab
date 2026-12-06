"""Desktop Assistant chat widgets and conversation state."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .message_bubble import MessageBubble
    from .panel import ChatPanel

__all__ = ["ChatPanel", "MessageBubble"]


def __getattr__(name: str):
    if name == "ChatPanel":
        from .panel import ChatPanel  # noqa: PLC0415

        return ChatPanel
    if name == "MessageBubble":
        from .message_bubble import MessageBubble  # noqa: PLC0415

        return MessageBubble
    raise AttributeError(name)
