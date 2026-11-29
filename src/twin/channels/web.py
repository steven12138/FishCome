"""In-process sandbox channel for the web dashboard.

Messages injected here never leave the process; with `dry_run` they become
preview rows, and with real sends they get a normal receipt in the store.
"""

from uuid import uuid4

from ..events import Message


class Web:
    name = "web"

    def allows(self, chat_id: str) -> bool:
        return True

    async def run(self, inbox):
        return

    async def send(self, target: Message, text: str, by_agent: bool = True) -> Message:
        return Message(self.name, target.chat_id, uuid4().hex, "owner", "我", text,
                       outgoing=True, by_agent=by_agent, chat_title=target.chat_title)
