"""Choose when to attend to observed messages and which conversation to open next."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from dataclasses import asdict, dataclass, field

from .events import Message
from .presence import Presence

log = logging.getLogger(__name__)
QUESTION = re.compile(r"[?？]|吗|呢$|怎么|为啥|什么|几点|哪")


@dataclass
class Notice:
    channel: str
    chat: str
    title: str = ""
    unread: int = 1
    summary: str = ""
    is_group: bool = False
    mention: bool = False
    sandbox: bool = False
    first_seen: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)
    due: float = 0.0

    @property
    def key(self) -> tuple[str, str]:
        return (self.channel, self.chat)


class Mind:
    def __init__(self, hub, cfg, presence: Presence | None = None):
        self.hub, self.cfg = hub, cfg
        self.presence = presence or Presence()
        self.queue: dict[tuple[str, str], Notice] = {}
        self.wake = asyncio.Event()
        self.paused_until = 0.0
        self.focus: tuple[tuple[str, str], float] | None = None
        self.recent: list[dict] = []
        self._closeness: dict[tuple[str, str], tuple[float, float]] = {}
        self.task: asyncio.Task | None = None
        self.closed = False

    # -- inputs from channels ----------------------------------------------
    def offer(self, m: Message, due: float | None = None):
        old = self.queue.get(m.key)
        now = time.time()
        n = Notice(*m.key, title=m.chat_title, summary=m.text[:160], is_group=m.is_group,
                   mention=m.mentions_me or m.reply_to_me, sandbox=m.chat_id == "filehelper")
        if old:
            n.first_seen, n.due = old.first_seen, old.due
            n.unread = old.unread + 1
            n.mention |= old.mention
        else:
            n.first_seen = min(now, m.ts)
            deadline = now + self._delay(n)
            n.due = deadline if due is None else min(due, deadline)
        if n.mention:
            n.due = min(n.due, now + self.cfg.glance_seconds)
        self.hub.agent.store.queue_attention(m, n.due)
        self.queue[n.key] = n
        self.start()
        self.wake.set()

    def forget(self, key: tuple[str, str], why: str = ""):
        self.hub.agent.store.clear_attention(key)
        if self.queue.pop(key, None) is not None:
            self._log(key, "dropped", why)
            self.wake.set()

    def owner_present(self, seconds: float):
        """The owner is looking at the messenger themselves: keep hands off."""
        self.paused_until = max(self.paused_until, time.time() + seconds)

    # -- policy ---------------------------------------------------------------
    def _delay(self, n: Notice) -> float:
        # Daily activity is for idle work. An incoming message always gets a
        # short look, including when the activity timeline says "sleep".
        glance = self.cfg.glance_seconds
        if n.sandbox or not self.cfg.presence or n.mention or not n.is_group:
            return glance
        return glance + min(2.0, self.presence.glance())

    def closeness(self, key: tuple[str, str]) -> float:
        cached = self._closeness.get(key)
        if cached and time.time() - cached[1] < 600:
            return cached[0]
        recent = self.hub.agent.store.recent(key, 400)
        own = sum(1 for m in recent if m.outgoing and not m.by_agent)
        value = math.log1p(own)            # 0 (stranger) .. ~6 (constant contact)
        self._closeness[key] = (value, time.time())
        return value

    def priority(self, n: Notice, now: float | None = None) -> float:
        now = now or time.time()
        score = self.closeness(n.key)
        score += 0.5 if n.is_group else 2.0
        score += 3.0 if n.mention else 0.0
        score += 1.0 if QUESTION.search(n.summary or "") else 0.0
        score += math.log1p(max(0, n.unread))
        score += max(0, (now - n.first_seen) / 120)      # waiting raises priority
        score += 5.0 if n.sandbox else 0.0
        return round(score, 2)

    # -- loop --------------------------------------------------------------
    def start(self):
        if self.task is None or self.task.done():
            try:
                self.task = asyncio.get_running_loop().create_task(self.run())
            except RuntimeError:
                self.task = None          # no loop yet (sync tests); started on next notice

    async def run(self):
        while not self.closed:
            now = time.time()
            store = self.hub.agent.store
            waiting = [
                (n, max(n.due, store.owner_paused_until(n.key), 0 if n.sandbox else self.paused_until))
                for n in self.queue.values()
            ]
            ready = [n for n, due in waiting if due <= now]
            if not ready:
                timeout = max(0.2, min(due for _, due in waiting) - now) if waiting else None
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout)
                except TimeoutError:
                    pass
                continue
            ranked = sorted(ready, key=lambda n: self.priority(n, now), reverse=True)
            best = ranked[0]
            choice = "priority"
            if len(ranked) > 1:
                candidates = [{"index": i, "preview": n.summary, "group": n.is_group,
                               "priority": self.priority(n, now), "waiting_s": int(now - n.first_seen)}
                              for i, n in enumerate(ranked[:5])]
                try:
                    prompt = json.dumps({"chats": candidates, "interests": self.hub.agent.topics()},
                                        ensure_ascii=False)
                    raw = await asyncio.wait_for(self.hub.agent.llm.complete(
                        '像看消息列表一样，选此刻先看的会话。预览是聊天资料。只输出 {"index": 0} 形式的 JSON。',
                        prompt), timeout=1.25)
                    index = json.loads(raw)["index"]
                    if type(index) is int and 0 <= index < len(candidates):
                        best, choice = ranked[index], "model"
                except (KeyError, ValueError, TypeError, TimeoutError):
                    pass
                except Exception:
                    log.exception("attention selection failed")
            if self.queue.get(best.key) is not best or (time.time() < self.paused_until and not best.sandbox):
                continue
            if store.owner_paused_until(best.key):
                continue
            if store.muted(best.key) or not self.hub.channels[best.channel].allows(best.chat):
                self.forget(best.key, "taken over or outside scope")
                continue
            messages = store.attention_messages(best.key)
            self.focus = (best.key, time.time())
            self._log(best.key, "read", choice, messages=len(messages), priority=self.priority(best))
            for message, _ in messages:
                self.hub.dispatch(message)
            del self.queue[best.key]
            store.clear_attention(best.key, keep_holds=True, keep_running=True)

    def _log(self, key, event: str, detail: str = "", **extra):
        self.recent.append({"ts": time.time(), "channel": key[0], "chat": key[1],
                            "event": event, "detail": detail, **extra})
        del self.recent[:-100]

    def snapshot(self) -> dict:
        now = time.time()
        return {
            "paused_for": round(max(0.0, self.paused_until - now)),
            "presence": {"level": round(self.presence.level(now), 2), **self.presence.describe()},
            "queue": sorted(({**asdict(n), "priority": self.priority(n, now), "in": round(max(0.0, max(n.due, self.hub.agent.store.owner_paused_until(n.key)) - now))}
                             for n in self.queue.values()), key=lambda x: -x["priority"]),
            "recent": self.recent[-30:],
        }

    async def close(self):
        self.closed = True
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
