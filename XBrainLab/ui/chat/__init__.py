"""Desktop Assistant chat widgets and conversation state."""

from typing import TYPE_CHECKING, Any

from XBrainLab import _load_export

if TYPE_CHECKING:
    from .message_bubble import MessageBubble
    from .panel import ChatPanel

__all__ = ["ChatPanel", "MessageBubble"]


def __getattr__(name: str) -> Any:
    return _load_export(
        name, __name__, {"ChatPanel": ".panel", "MessageBubble": ".message_bubble"}
    )
