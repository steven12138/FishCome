import asyncio
from uuid import uuid4

from ..events import Message
from .base import Inbox


class Console:
    name = "console"

    def allows(self, chat_id: str) -> bool:
        return True

    async def run(self, inbox: Inbox):
        print("输入对方消息。/me TEXT 模拟本人发言，/typing 模拟接管，/quit 退出。", flush=True)
        while True:
            try:
                line = await asyncio.to_thread(input)
            except EOFError:
                return
            if line == "/quit":
                return
            if line == "/typing":
                inbox.owner_typing((self.name, "local"))
            elif line.strip():
                owner = line.startswith("/me ")
                inbox.receive(Message(self.name, "local", uuid4().hex, "owner" if owner else "peer",
                                      "我" if owner else "对方", line[4:] if owner else line, outgoing=owner))

    async def send(self, target: Message, text: str, by_agent: bool = True) -> Message:
        print(text, flush=True)
        return Message(self.name, target.chat_id, uuid4().hex, "owner", "我", text, outgoing=True, by_agent=by_agent)
