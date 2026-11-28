"""In-process channel used by the OpenAI-compatible chat bridge.

Replies are stored like any other delivered message; the HTTP handler reads the
`api` conversation from the store and returns it to the client. Nothing leaves
the process.
"""

from uuid import uuid4

from ..events import Message


class API:
    name = "api"

    def allows(self, chat_id: str) -> bool:
        return True

    async def run(self, inbox):
        return

    async def send(self, target: Message, text: str, by_agent: bool = True) -> Message:
        return Message(self.name, target.chat_id, uuid4().hex, "owner", "我", text,
                       outgoing=True, by_agent=by_agent, chat_title=target.chat_title)
