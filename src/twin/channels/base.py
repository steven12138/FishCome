"""Transport contract. Channel IDs and message IDs are stable native identifiers."""

from typing import Protocol

from ..events import Message
from ..memory.store import Chat


from wxkit.errors import DeliveryError  # noqa: E402,F401  (one class for every transport)


class Inbox(Protocol):
    def receive(self, message: Message) -> None: ...
    def owner_typing(self, key: Chat, minutes: float | None = None) -> None: ...


class Channel(Protocol):
    name: str

    def allows(self, chat_id: str) -> bool: ...
    async def run(self, inbox: Inbox) -> None: ...
    async def send(self, target: Message, text: str, by_agent: bool = True) -> Message:
        """Return the confirmed outgoing message with its native ID.

        `by_agent=False` marks text the owner typed in the control UI."""
        ...
