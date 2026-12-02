import asyncio
import dataclasses
import logging
import time
from collections.abc import Callable
from uuid import uuid4

from .agent import Agent
from .channels.base import Channel
from .events import Message
from .memory.store import Chat
from . import cat_mode
from .mind import Mind
from .presence import Presence
from .rhythm import Rhythm
from .session import SessionActor
from .takeover import TakeoverGate

log = logging.getLogger(__name__)


async def supervise_channel(channel, hub):
    """Restart a failed channel task without taking the local bridge offline."""
    delay = 2
    logger = log
    while not hub.closed:
        started = time.monotonic()
        try:
            await channel.run(hub)
            if hub.closed:
                return
            raise RuntimeError("通道任务意外退出")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if time.monotonic() - started > 60:
                delay = 2
            hub.channel_errors[channel.name] = (
                f"{type(error).__name__}: {error}，{delay} 秒后重新连接")
            logger.exception("channel %s stopped; retry in %ss", channel.name, delay)
            await asyncio.sleep(delay)
            hub.channel_errors.pop(channel.name, None)
            delay = min(30, delay * 2)


class Hub:
    def __init__(self, agent: Agent, channels: list[Channel], output: Callable[[str], None] = print,
                 gate: TakeoverGate | None = None):
        self.agent, self.output, self.gate = agent, output, gate
        self.channels: dict[str, Channel] = {}
        for channel in channels:
            self.add_channel(channel)
        self.channel_errors: dict[str, str] = {}
        self.sessions: dict[Chat, SessionActor] = {}
        from .stream import Stream
        self.stream = Stream(agent.store)         # the one train of thought shared by every chat
        self.stream.backfill()
        self.mind = Mind(self, agent.cfg.mind, Presence.learn(agent.store.style_history(4000)))
        from .life import Life
        self.life = Life(self)
        from .initiative import Initiative
        self.initiative = Initiative(self)
        agent.life = self.life
        self.engaged: dict[Chat, float] = {}
        agent.engaged = self.engaged
        agent.hub = self
        # Attention saved by an earlier run (e.g. desktop banners hours ago) is stale:
        # those messages were seen or answered elsewhere since.
        agent.store.prune_attention(time.time() - 2 * 3600)
        self._last_owner: dict[Chat, Message] = {}
        from .brain import Brain
        from .tools import python as python_tool, browser as browser_tool
        python_tool.configure(agent.cfg.data_dir, agent.cfg)
        browser_tool.configure(agent.cfg)
        self.brain = Brain(self)
        agent.store.on_media_update = self.brain.media_updated
        self.focus = None
        if agent.cfg.agent.loop == "focus":
            from .focus.loop import FocusLoop
            self.focus = FocusLoop(self)
        self.news = None        # Telegram news channels reader (news.py), when configured
        self.telegram = None    # channels.telegram_setup.TelegramSetup in the bridge: owns Telegram (login, channel, news)
        self.closed = False
        self._tasks: set[asyncio.Task] = set()

    def start_heartbeat(self):
        from .interests import Interests
        self.life.start()
        if self.focus is not None:
            # Idle-time work (intentions coming due, reflection, memory tidying, the semantic index)
            # lives in the loop: start it now instead of at the first message after a restart.
            self.focus.ensure_running()
        self.restore_attention()

        def idle():
            return (not self.life.resting and not self.mind.queue and not (self.gate and self.gate.pending)
                    and all(not a.driver or a.driver.done() for a in self.sessions.values()))

        async def background():
            jobs = [Interests(self.agent).heartbeat(idle)]
            if self.agent.cfg.agent.python_tools:
                jobs.append(self._python_base())
            from . import news
            if self.telegram is not None:
                jobs.append(self.telegram.run())
            elif news.configured(self.agent.cfg):
                telegram = self.channels.get("telegram")     # same session file: share its client
                self.news = news.TelegramNews(self.agent.cfg, self.agent.store,
                                              getattr(telegram, "client", None))
                jobs.append(self.news.run())
            if jobs:
                await asyncio.gather(*jobs)
            else:
                await asyncio.Event().wait()
        return asyncio.create_task(background())

    async def _python_base(self):
        """The sandbox's venv gets sympy/numpy/scipy/… once, in the background."""
        from .tools import python as python_tool
        import logging
        try:
            if await python_tool.prepare():
                logging.getLogger(__name__).info("python sandbox: base packages installed")
        except Exception as error:
            logging.getLogger(__name__).warning("python sandbox: base packages failed: %s", error)

    def add_channel(self, channel: Channel):
        """Register a channel. Its allows() also says no to blacklisted chats, so no path
        (replies, initiative, wake, the console's lists) talks there."""
        if not getattr(channel, "_blacklist_aware", False):
            store, own = self.agent.store, channel.allows
            channel.allows = lambda chat_id: not store.blocked((channel.name, chat_id)) and own(chat_id)
            channel._blacklist_aware = True
        self.channels[channel.name] = channel

    def block(self, key: Chat, title: str = "") -> int:
        """Blacklist a chat for good: never answered, never read (see Store.block)."""
        key = tuple(key)
        title = title or next((m.chat_title for m in reversed(self.agent.store.recent(key, 5)) if m.chat_title), "")
        moved = self.agent.store.block(key, title)
        self.engaged.pop(key, None)
        self.mind.forget(key, "blacklisted")
        if self.focus is not None:
            self.focus.forget_chat(key)
        log.info("blacklisted %s/%s (%s messages set aside)", *key, moved)
        return moved

    def unblock(self, key: Chat) -> int:
        moved = self.agent.store.unblock(tuple(key))
        # Start from its current end, like a chat that just came into scope: what was said while
        # it was blacklisted is not replayed.
        getattr(self.channels.get(key[0]), "cursors", {}).pop(key[1], None)
        log.info("removed %s/%s from the blacklist (%s messages back)", *key, moved)
        return moved

    def restore_attention(self, only_channel: str | None = None) -> int:
        """Messages that were waiting to be looked at when the process stopped: queue them again."""
        if self.focus is not None:
            # The one loop keeps its own queue; the per-chat attention store is not used there.
            return self.focus.restore(only_channel)
        restored = 0
        already_queued = set(self.mind.queue)
        for message, due in self.agent.store.attention_messages(include_holds=True, include_running=True):
            if only_channel is not None and message.channel != only_channel:
                continue
            if message.key in already_queued and not self.agent.store.reply_is_running(message):
                continue
            channel = self.channels.get(message.channel)
            if (channel is None or not getattr(channel, "ready", True)
                    or not channel.allows(message.chat_id) or self.agent.store.muted(message.key)):
                continue
            if getattr(channel, "attention", False):
                self.mind.offer(message, due=min(abs(due), time.time() + 5))
                restored += 1
        if restored:
            log.info("restored %s waiting message(s) after restart", restored)
        return restored

    def receive(self, message: Message):
        markers = self.agent.cfg.agent.foreign_ai_markers
        if (message.outgoing and not message.by_agent and markers
                and any(marker in message.text for marker in markers)):
            # Written by another bot on the owner's account: not the owner's words,
            # and not a sign that the owner is in this chat.
            message = dataclasses.replace(message, by_agent=True)
        channel = self.channels.get(message.channel)
        if message.chat_id in getattr(channel, "blocked", ()):
            return      # the channel's own blocklist (config): not even stored
        if self.closed or not self.agent.store.add(message):
            return      # already seen, or blacklisted (Store.add refuses those)
        if not channel.allows(message.chat_id):
            return
        self._hear(message)
        if self.focus is None and self.agent.cfg.wechat.cat_mode_enabled and (switch := cat_mode.command(
                message, owner_ids=self.agent.cfg.agent.owner_ids,
                owner_names=self.agent.cfg.agent.owner_names)):
            # Remember the contact's request itself, so the mode doesn't lapse when the
            # message scrolls out of the recent window.
            self.agent.store.set_cat_mode(message.key, switch == "on", ts=message.ts)
        if self.focus is not None and message.channel not in self.agent.store.SYNTHETIC:
            # One person, one loop: every message goes to its chat's screen; the loop decides
            # when to look and what to do. Twin keeps the owner-takeover clock.
            if message.kind != "notification":
                self.focus.offer(message)
            if message.outgoing and not message.by_agent and message.channel == "wechat":
                self._owner_spoke(message)
            return
        if self.brain.routes(message.key):
            # An outside brain (MaiBot) decides and writes replies here; it sees every message,
            # the owner's own included. Twin keeps the owner-takeover clock.
            self.brain.publish(message)
            if message.outgoing and not message.by_agent and message.channel == "wechat":
                self._owner_spoke(message)
            return
        if message.outgoing:
            if (message.channel == "wechat" and message.chat_id == "filehelper"
                    and message.chat_id == self.agent.cfg.wechat.sandbox_chat and not message.by_agent):
                message = dataclasses.replace(message, outgoing=False)
            elif not message.by_agent:
                if message.channel == "wechat":
                    self._owner_spoke(message)
                else:
                    self.owner_typing(message.key)
                return
            else:
                return
        if message.kind == "system" or self.agent.store.muted(message.key):
            return
        group_turn = False
        if message.is_group:
            from .group import batch_group_turn, evaluate

            group_turn = batch_group_turn(self.agent.cfg, message)
            if not group_turn:
                history = self.agent.store.recent(message.key, self.agent.cfg.groups.window + 1)
                relevance = evaluate(message, history, self.agent.cfg)
                if (self.engaged.get(message.key, 0) > time.time() and not relevance.wake
                        and (message.channel != "wechat" or relevance.score >= 2)):
                    relevance = dataclasses.replace(relevance, wake=True,
                                                    reasons=(*relevance.reasons, "主人让我参与这个群的讨论"))
                self.agent.store.log_relevance(message, relevance)
                if not relevance.wake:
                    return
        if message.channel == "wechat" and self.agent.store.owner_paused_until(message.key):
            if message.kind != "notification":
                self.mind.offer(message)
            return
        if (self.gate and self.gate.watched and not message.is_group
                and message.channel not in self.agent.store.SYNTHETIC and self.is_preview(*message.key)):
            # Hold for the owner's decision without blocking the channel or other chats.
            if getattr(channel, "attention", False) and message.kind != "notification":
                self.agent.store.queue_attention(message, -(time.time() + self.gate.hold_seconds))
            task = asyncio.create_task(self._gated(message, self._last_owner.get(message.key)))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            return
        if message.kind == "notification":
            return  # Unmatched desktop banner: explicit owner wake only.
        if getattr(channel, "attention", False) and not group_turn:
            self.mind.offer(message)
        else:
            self.dispatch(message)

    async def _gated(self, message: Message, owner_before: Message | None):
        if self._last_owner.get(message.key) is not owner_before:
            return
        try:
            # The mode may change between receive() and this task's first step.
            action = (await self.gate.offer(message, message.chat_title, timeout_action="scheduled")
                      if self.is_preview(*message.key) else "scheduled")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("takeover gate failed; handing %s to the agent", message.key)
            action = "agent"
        if self.closed or self._last_owner.get(message.key) is not owner_before:
            return
        self.agent.store.release_hold(message)
        if action == "takeover":
            self.owner_typing(message.key)
        elif action in ("scheduled", "agent") and not self.agent.store.muted(message.key):
            if action == "scheduled" and message.kind == "notification":
                return
            if action == "scheduled" and getattr(self.channels[message.channel], "attention", False):
                self.mind.offer(message)
            else:
                queued = self.agent.store.attention_messages(message.key)
                if queued:
                    self.mind.forget(message.key, "owner wake")
                    for prior, _ in queued:
                        self.dispatch(prior)
                self.dispatch(message)
        elif action == "ignore":
            self.mind.forget(message.key, "owner ignored chat")

    def _hear(self, message: Message):
        """Put what reaches the mind into the stream: private messages, @s, and the owner's own words."""
        if message.kind == "system" or time.time() - message.ts > 6 * 3600 or message.by_agent:
            return
        title = message.chat_title or message.chat_id
        if message.outgoing:
            self.stream.note("owner", title, message.text, message.key, ts=message.ts)
        elif not message.is_group or message.mentions_me or message.reply_to_me:
            who = message.sender_name or "对方"
            text = message.render(300)
            self.stream.note("heard", title, f"{who}：{text}" if message.is_group else text, message.key, ts=message.ts)

    def dispatch(self, message: Message):
        from .group import batch_group_turn

        if self.focus is not None:
            self.focus.offer(message)
            return

        if message.channel == "wechat" and message.chat_id != self.agent.cfg.wechat.sandbox_chat:
            self.agent.store.queue_attention(message, time.time(), running=True)
        actor = self.sessions.get(message.key)
        if actor is None:
            contact = self.agent.cfg.contacts.get(":".join(message.key), {})
            if message.channel == "api":
                # The chat bridge is interactive: keep the debounce short.
                rhythm = Rhythm({"quiet": 0.2, "active": 0.4, "cap": 1.0, "mentioned": 0.2,
                                 "latency": 0.2, "max_latency": 1.0, "followup": 0.5,
                                 "max_gap": 0.4, "chars_per_second": 80})
                preview = False
            else:
                rhythm = Rhythm(self.agent.cfg.rhythm | contact.get("rhythm", {}))
                preview = self.is_preview(message.channel, message.chat_id)
            actor = SessionActor(self.agent, rhythm, preview, self.deliver)
            self.sessions[message.key] = actor
        actor.put(message, group_turn=batch_group_turn(self.agent.cfg, message))

    def takeover_seconds(self, key: Chat) -> float:
        saved = self.agent.store.takeover_clock(key)
        if saved is not None:
            return saved
        if key[0] == "wechat":
            return self.agent.cfg.wechat.owner_pause_seconds
        return 60 * self.agent.cfg.agent.takeover_minutes

    def takeover_clock(self, key: Chat) -> dict:
        store = self.agent.store
        return {
            "takeover_seconds": self.takeover_seconds(key),
            "takeover_until": max(store.muted_until(key), store.owner_paused_until(key)) or None,
        }

    def _owner_spoke(self, message: Message):
        key = message.key
        self._last_owner[key] = message
        remaining = self.takeover_seconds(key) - max(0, time.time() - message.ts)
        self.agent.store.owner_pause(key, max(0, remaining))
        self.mind.forget(key, "owner replied")
        if self.gate:
            self.gate.owner_replied(key)
        if actor := self.sessions.get(key):
            actor.takeover()

    def owner_typing(self, key: Chat, minutes: float | None = None):
        if self.closed or not self.channels[key[0]].allows(key[1]):
            return
        minutes = self.takeover_seconds(key) / 60 if minutes is None else minutes
        until = time.time() + 60 * minutes
        # A short "owner is looking" hold must not shorten a longer takeover.
        self.agent.store.mute(key, max(until, self.agent.store.muted_until(key)))
        self.mind.forget(key, "owner takeover")
        if actor := self.sessions.get(key):
            actor.takeover()

    # -- owner controls (used by the web UI) -------------------------------
    def resume(self, key: Chat):
        """End a takeover so the agent answers this chat again."""
        self.agent.store.unmute(key)
        self.agent.store.owner_pause(key, 0)
        self.mind.wake.set()

    def _target(self, key: Chat) -> Message:
        last = next((m for m in reversed(self.agent.store.recent(key, 50)) if not m.outgoing), None)
        if last is not None:
            return last
        return Message(key[0], key[1], "", "", "", "", is_group=key[1].endswith("@chatroom"))

    async def image_as_owner(self, key: Chat, path: str) -> Message:
        """The owner sends a picture from the console; pauses automatic replies like their text does."""
        channel = self.channels[key[0]]
        if not channel.allows(key[1]) or not hasattr(channel, "send_image"):
            raise ValueError("这个聊天不能发图片")
        target = self._target(key)
        if key[0] == "wechat" and key[1] != self.agent.cfg.wechat.sandbox_chat:
            self._owner_spoke(dataclasses.replace(target, text="", kind="image", ts=time.time(), outgoing=True))
        return await channel.send_image(target, path, by_agent=False)

    async def reply_as_owner(self, key: Chat, text: str) -> Message:
        """Send the owner's own words and pause upcoming automatic replies."""
        channel = self.channels[key[0]]
        if not channel.allows(key[1]):
            raise ValueError("chat is not in reply_chats")
        if getattr(channel, "preview_only", False):
            raise ValueError("桌面通知通道只生成预览，请在微信里发送")
        sandbox = key[0] == "wechat" and key[1] == self.agent.cfg.wechat.sandbox_chat
        target = self._target(key)
        if not sandbox:
            if key[0] == "wechat":
                self._owner_spoke(dataclasses.replace(target, text=text, ts=time.time(), outgoing=True))
            else:
                self.owner_typing(key)
        receipt = await channel.send(target, text, by_agent=False)
        receipt = dataclasses.replace(receipt, by_agent=False)
        self.agent.store.add(receipt)
        if sandbox:
            # The sandbox is for trying the agent: what you type there is someone talking to it.
            self.dispatch(dataclasses.replace(receipt, outgoing=False, sender_id="sandbox", sender_name="测试"))
        return receipt

    async def send_preview(self, key: Chat, preview_id: str, text: str | None = None) -> Message:
        """Owner approved (optionally edited) a dry-run preview: deliver it for real."""
        preview = self.agent.store.get_preview(key, preview_id)
        if preview is None:
            raise KeyError(preview_id)
        channel = self.channels[key[0]]
        if not channel.allows(key[1]):
            raise ValueError("chat is not in reply_chats")
        if preview.kind == "image" and preview.media:
            # An approved picture goes out as it is (a text edit would replace it).
            if text is not None and text.strip() and text.strip() != preview.text.strip():
                raise ValueError("图片预览只能直接发送或丢弃")
            receipt = await channel.send_image(self._target(key), preview.media, by_agent=True, caption=preview.text)
            self.agent.store.delete_preview(key, preview_id)
            return receipt
        body = (text if text is not None else preview.text).strip()
        if not body:
            raise ValueError("empty reply")
        edited = body != preview.text.strip()
        target = self._target(key)
        # An edited draft is the owner's wording: it counts as their message
        # (style samples) and the before/after pair teaches the agent.
        if edited and key[0] == "wechat" and key[1] != self.agent.cfg.wechat.sandbox_chat:
            self._owner_spoke(dataclasses.replace(target, text=body, ts=time.time(), outgoing=True))
        receipt = await channel.send(target, body, by_agent=not edited)
        receipt = dataclasses.replace(receipt, by_agent=not edited)
        self.agent.store.add(receipt)
        self.agent.store.delete_preview(key, preview_id)
        if edited:
            context = [m.text for m in self.agent.store.recent(key, 12)
                       if not m.outgoing and m.ts <= preview.ts][-3:]
            self.agent.store.add_correction(key, " / ".join(context), preview.text, body)
        return receipt

    def wake(self, key: Chat) -> Message:
        """Owner asks the agent to look at this chat now (e.g. a group it ignored)."""
        if not self.channels[key[0]].allows(key[1]):
            raise ValueError("chat is not in reply_chats")
        last = next((m for m in reversed(self.agent.store.recent(key, 50)) if not m.outgoing), None)
        if last is None:
            raise ValueError("no incoming message to answer")
        self.resume(key)
        if self.focus is not None:
            self.focus.internal("主人让我看一下这个聊天", key)
            return last
        self.mind.forget(key, "owner wake")
        self.dispatch(last)
        return last

    def engage(self, key: Chat, minutes: float) -> float:
        """Join a group's discussion for a while (0 minutes = stop) and look at it now."""
        if not self.channels[key[0]].allows(key[1]):
            raise ValueError("chat is not in scope")
        until = time.time() + 60 * max(0.0, minutes) if minutes > 0 else 0.0
        if until:
            already_engaged = self.engaged.get(key, 0) > time.time()
            self.engaged[key] = until
            self.agent.store.unmute(key)
            if self.focus is not None:
                if not already_engaged:
                    self.focus.internal(f"主人让我参与这个群的讨论（接下来 {minutes:g} 分钟），看看大家在聊什么，有合适的就加入", key)
            elif not already_engaged and key not in self.mind.queue:
                task = asyncio.create_task(self.initiative.join_group(key))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
        else:
            self.engaged.pop(key, None)
        return until

    def discard_preview(self, key: Chat, preview_id: str | None = None):
        self.agent.store.delete_preview(key, preview_id)

    def inbox(self) -> list[dict]:
        """Every chat the agent may answer, with its state for the control surface."""
        store = self.agent.store
        pending = {(p["channel"], p["chat"]): p for p in (self.gate.snapshot()["pending"] if self.gate else [])}
        rows = []
        for name, channel in self.channels.items():
            if name in store.SYNTHETIC:
                continue
            chats = list(getattr(channel, "allowed", ()) or ())
            # Scope-wide channels: also every in-scope chat active in the last 3 days.
            active = store.db.execute(
                "SELECT chat, max(ts) AS last FROM messages WHERE channel=? AND ts>? "
                "GROUP BY chat ORDER BY last DESC LIMIT 80", (name, time.time() - 3 * 86400)).fetchall()
            chats += [chat for chat, _ in active if chat not in chats and channel.allows(chat)]
            for chat in chats:
                key = (name, chat)
                recent = store.recent(key, 1)
                last = recent[-1] if recent else None
                actor = self.sessions.get(key)
                rows.append({
                    "channel": name, "chat": chat,
                    "preview_only": getattr(channel, "preview_only", False),
                    "title": (last.chat_title if last else "") or getattr(channel, "titles", {}).get(chat, chat),
                    "last": dataclasses.asdict(last) if last else None,
                    "muted_until": store.muted_until(key) or None,
                    "send_mode": store.send_mode(key),
                    "preview": self.is_preview(*key),
                    "owner_paused_until": store.owner_paused_until(key) or None,
                    **self.takeover_clock(key),
                    # The focus loop works one chat at a time: that chat is busy while its turn runs
                    # (scripts/twin.sh waits on this before stopping, so a reply isn't cut in half).
                    "busy": bool(actor and actor.worker and not actor.worker.done())
                            or bool(self.focus and self.focus.busy
                                    and self.focus.current in (key, ("focus", "main"))),
                    "active_turn": (actor.active_turn or None) if actor and actor.worker and not actor.worker.done() else None,
                    "previews": [dataclasses.asdict(m) for m in store.preview_history(key, 5)],
                    "pending": pending.get(key),
                    "impression": (store.impression(key) or {}).get("text", ""),
                    "engaged_until": self.engaged.get(key) if self.engaged.get(key, 0) > time.time() else None,
                })
        return rows

    def is_preview(self, channel, chat: str | None = None):
        if channel == "api" or getattr(self.channels[channel], "preview_only", False):
            return channel != "api"
        mode = self.agent.store.send_mode((channel, chat)) if chat else None
        if mode == "auto":
            return False          # the owner handed this one chat to the agent
        if mode == "preview":
            return True           # this chat always waits for approval
        return self.agent.cfg.agent.dry_run

    def sync_send_mode(self, key: Chat) -> bool:
        """Apply the effective mode to the active reply and any waiting prompt."""
        preview = self.is_preview(*key)
        if actor := self.sessions.get(key):
            actor.preview = preview
        if self.gate and not preview:
            self.gate.release_to_agent(key)
        return preview

    async def deliver(self, target: Message, text: str, *, quote: bool = False,
                      mentions: list[str] | tuple[str, ...] = (), **freshness):
        """freshness (fresh=False: send regardless) goes to channels whose send_reply checks for newer lines.
        quote (reply to `target`) and mentions (@ names) reach channels that support them (rich_reply)."""
        channel = self.channels[target.channel]
        if not channel.allows(target.chat_id):
            raise ValueError("reply target no longer allowed")
        if self.is_preview(target.channel, target.chat_id):
            shown = "".join(f"@{m} " for m in mentions) + text
            if quote:
                shown = f"↩「{(target.text or '')[:20]}」 {shown}"
            self.agent.store.preview(Message(
                target.channel, target.chat_id, uuid4().hex, "owner",
                self.agent.cfg.agent.owner_name, shown, outgoing=True, by_agent=True,
                chat_title=target.chat_title))
            self.output(f"[preview {target.channel}/{target.chat_id}] {shown}")
            return
        if hasattr(channel, "send_reply"):
            if getattr(channel, "rich_reply", False):
                freshness = {**freshness, "quote": quote, "mentions": list(mentions)}
            receipt = await channel.send_reply(target, text, **freshness)
        else:
            receipt = await channel.send(target, text)
        self.agent.store.add(receipt)
        self.stream.note("said", target.chat_title or target.chat_id, text, target.key)

    async def deliver_image(self, target: Message, path: str, caption: str = ""):
        """A picture from the agent: previewed like text in dry-run, otherwise sent."""
        channel = self.channels[target.channel]
        if not channel.allows(target.chat_id):
            raise ValueError("reply target no longer allowed")
        if not hasattr(channel, "send_image"):
            raise ValueError(f"{target.channel} 通道不支持发图片")
        if self.is_preview(target.channel, target.chat_id):
            self.agent.store.preview(Message(
                target.channel, target.chat_id, uuid4().hex, "owner",
                self.agent.cfg.agent.owner_name, caption, outgoing=True, by_agent=True,
                chat_title=target.chat_title, kind="image", media=str(path)))
            self.output(f"[preview {target.channel}/{target.chat_id}] [图片] {path}")
            return
        send = getattr(channel, "send_image_reply", channel.send_image)
        receipt = await send(target, path, caption=caption)
        self.agent.store.add(receipt)
        self.stream.note("said", target.chat_title or target.chat_id, receipt.render(200), target.key)

    async def drain(self):
        for actor in list(self.sessions.values()):
            if actor.driver:
                await actor.driver

    async def close(self):
        self.closed = True
        if self.focus is not None:
            await self.focus.close()
        await self.life.close()
        await self.mind.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        for actor in self.sessions.values():
            actor.takeover()
        await self.drain()
        reflections = [a.reflection for a in self.sessions.values() if a.reflection]
        for task in reflections:
            task.cancel()
        await asyncio.gather(*reflections, return_exceptions=True)
