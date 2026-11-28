"""Human takeover gate for incoming private messages.

When a control surface (the web UI) is watching a chat in preview mode, a new
private message is held for up to ``hold_seconds`` so the owner can choose:

* ``takeover`` – mute the agent in this chat and answer personally,
* ``agent``    – let the agent handle it now,
* ``ignore``   – keep the message, do not reply.

Nobody watching, or no answer in time, means ``agent``: the twin keeps working
unattended. Holds are per chat: further messages from the same chat join the
open hold instead of stacking prompts, and other chats are never blocked (the
Hub awaits the gate in a per-chat task, not in the channel's poll loop).
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from uuid import uuid4

from .events import Message

ACTIONS = {"takeover", "agent", "ignore"}


@dataclass
class Pending:
    id: str
    key: tuple[str, str]
    title: str
    events: list[Message]
    created_at: float
    deadline: float
    future: asyncio.Future

    def snapshot(self) -> dict:
        last = self.events[-1]
        return {
            "id": self.id,
            "channel": self.key[0],
            "chat": self.key[1],
            "title": self.title,
            "sender": last.sender_name,
            "messages": [{"id": e.msg_id, "text": e.text, "ts": e.ts, "kind": e.kind} for e in self.events],
            "text": last.text,
            "ts": last.ts,
            "created_at": self.created_at,
            "remaining": round(max(0.0, self.deadline - time.monotonic()), 1),
        }


@dataclass
class TakeoverGate:
    hold_seconds: float = 20.0
    watch_seconds: float = 15.0
    pending: dict[tuple[str, str], Pending] = field(default_factory=dict)
    history: list[dict] = field(default_factory=list)
    last_watch: float = float("-inf")

    def watch(self):
        """A UI polled the gate; hold new messages for a while."""
        self.last_watch = time.monotonic()

    @property
    def watched(self) -> bool:
        return self.hold_seconds > 0 and time.monotonic() - self.last_watch <= self.watch_seconds

    async def offer(self, event: Message, title: str = "", *, timeout_action: str = "agent") -> str:
        if not self.watched:
            return timeout_action
        key = event.key
        current = self.pending.get(key)
        if current is not None and not current.future.done():
            # Same chat already waiting: this message rides on that decision.
            current.events.append(event)
            return await asyncio.shield(current.future)
        loop = asyncio.get_running_loop()
        pending = Pending(uuid4().hex, key, title or event.chat_title or key[1], [event],
                          time.time(), time.monotonic() + self.hold_seconds, loop.create_future())
        self.pending[key] = pending
        try:
            return await asyncio.wait_for(asyncio.shield(pending.future), timeout=self.hold_seconds)
        except TimeoutError:
            self._settle(pending, timeout_action, "timeout")
            return timeout_action
        finally:
            if self.pending.get(key) is pending:
                del self.pending[key]

    def _settle(self, pending: Pending, action: str, by: str):
        if not pending.future.done():
            pending.future.set_result(action)
            self.history.append({"id": pending.id, "channel": pending.key[0], "chat": pending.key[1],
                                 "title": pending.title, "action": action, "by": by, "ts": time.time(),
                                 "messages": len(pending.events)})
            del self.history[:-200]

    def decide(self, pending_id: str, action: str) -> bool:
        if action not in ACTIONS:
            raise ValueError(f"unknown takeover action {action!r}")
        for pending in self.pending.values():
            if pending.id == pending_id and not pending.future.done():
                self._settle(pending, action, "owner")
                return True
        return False

    def owner_replied(self, key: tuple[str, str]):
        if pending := self.pending.get(key):
            self._settle(pending, "handled", "owner")

    def release_to_agent(self, key: tuple[str, str]):
        if pending := self.pending.get(key):
            self._settle(pending, "scheduled", "auto")

    def snapshot(self) -> dict:
        return {
            "hold_seconds": self.hold_seconds,
            "watched": self.watched,
            "pending": [p.snapshot() for p in self.pending.values() if not p.future.done()],
            "history": self.history[-40:],
        }
