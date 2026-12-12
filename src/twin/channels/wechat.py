"""WeChat channel: session-database polling plus native background control.

Receiving only reads the shared session database until a conversation actually
has a new message; only then does it open that chat and read the native text
rows.  Sending goes through the client's own input field and Send button.
Desktop focus is never taken on purpose, and a brief activation by a native
selection is restored immediately.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time
from pathlib import Path

from wxkit.instance import Instance
from wxkit.errors import StaleReply
from wxkit.media import MediaStore, parse_sticker
from wxkit.native import TYPE_KINDS, NativeError, NativeMessage, WeChatNative, chunk_text

from ..config import Config
from ..events import Message
from ..memory.store import Store
from .base import DeliveryError, Inbox

log = logging.getLogger(__name__)


def instance_for(cfg: Config) -> Instance:
    """``[wechat] instance``: "host" (the owner's own client) or "sandbox:<name>" (see `wxkit sandbox`)."""
    return Instance.parse(cfg.wechat.instance, cfg.wechat.data_root)


def state_file(cfg: Config, stem: str) -> "Path":
    """Per-account state files: the host keeps the old names, a sandbox gets its own."""
    instance = instance_for(cfg)
    return cfg.data_dir / (f"{stem}.json" if instance.is_host else f"{stem}-{instance.name}.json")


def native_for(cfg: Config) -> WeChatNative:
    return WeChatNative(instance_for(cfg), state_file(cfg, "wechat-native"), cfg.agent.owner_name)


# What WeChat takes as a picture when pasted, by actual content (not the file's suffix).
_PASTEABLE = {"JPEG": ".jpg", "PNG": ".png", "GIF": ".gif"}


def _picture_format(path: Path) -> str:
    from PIL import Image
    try:
        with Image.open(path) as image:
            return image.format or ""
    except (OSError, ValueError):
        return ""


def _convert_picture(source: Path, stem: Path) -> Path:
    """A still becomes PNG, an animation GIF; the converted copy is kept next to the others."""
    from PIL import Image
    try:
        with Image.open(source) as image:
            animated = getattr(image, "n_frames", 1) > 1
            target = stem.with_suffix(".gif" if animated else ".png")
            if not target.exists():
                partial = target.with_name(target.name + ".part")
                if animated:
                    image.save(partial, format="GIF", save_all=True, loop=image.info.get("loop", 0),
                               duration=image.info.get("duration", 100), disposal=2)
                else:
                    image.save(partial, format="PNG")
                partial.replace(target)
    except (OSError, ValueError) as error:
        raise ValueError(f"图片打不开，没法转成微信能发的格式：{source.name}（{error}）") from error
    return target


def to_event(row: NativeMessage, channel: str, owner: str, title: str, owner_name: str,
             sender_name: str | None = None, agent_ids: set[int] | None = None) -> Message:
    """A native row as a Twin message."""
    outgoing = bool(owner) and row.sender == owner
    return Message(
        channel, row.chat, str(row.local_id), row.sender,
        owner_name if outgoing else (sender_name or row.sender_name or title), row.text,
        ts=row.timestamp_ms / 1000 if row.timestamp_ms else time.time(),
        outgoing=outgoing, by_agent=outgoing and row.local_id in (agent_ids or set()),
        is_group=row.is_group, mentions_me=row.mentions_me, reply_to_me=row.reply_to_me,
        kind=row.kind, chat_title=title, quote=row.quote, media=row.media,
    )


class WeChat:
    name = "wechat"
    attention = True     # the Hub's Mind decides when each chat gets looked at

    def __init__(self, cfg: Config, store: Store | None = None,
                 native: WeChatNative | None = None, on_ready=None):
        self.cfg = cfg
        self.config = cfg.wechat
        self.agent = cfg.agent
        self.store = store
        self.on_ready = on_ready
        self.native = native or native_for(cfg)
        self.allowed: set[str] = set()
        self.titles: dict[str, str] = {}
        self.cursors: dict[str, int] = {}
        self.seen: dict[str, tuple[int, int]] = {}
        self.agent_ids: dict[str, set[int]] = {}
        self.ui = asyncio.Lock()
        self.closed = False
        self.cursor_path = state_file(cfg, "wechat-cursors")
        self.ready = False
        self.focused = False
        self.last_poll = 0.0
        self.last_error = ""
        self.last_recovery = 0.0
        self.blocked: set[str] = set()
        self.verified_accounts: set[str] = set()
        self.failures: dict[str, tuple[int, float]] = {}
        self.synced: set[str] = set()
        self.initial_chats: list[str] = []
        self.media: MediaStore | None = None
        self.vision = None
        if self.config.media:
            self._open_media()
            if self.config.vision:
                from ..vision import Vision
                self.vision = Vision(cfg)
        self.media_text: dict[str, str] = {}   # msgsource uuid -> what that picture showed
        self.empty_reads: dict[str, tuple[int, int]] = {}
        self.by_svrid: dict[int, str] = {}     # server id -> how a non-text message reads
        self.follow_ups: dict[tuple[str, int], asyncio.Task] = {}

    def _open_media(self):
        """The account folder is known once the client is logged in (a sandbox may not be yet)."""
        if not self.config.media:
            return
        try:
            storage, owner = self.native.storage, self.native.owner
        except (AttributeError, NativeError):     # test doubles / not logged in yet
            return
        if self.media is None or self.media.storage != storage:
            self.media = MediaStore(storage, owner, self.cfg.data_dir / "media")

    async def _owner_active(self) -> bool:
        """The owner is using this client (host window focused); a sandbox never pauses."""
        check = getattr(self.native, "owner_active", None)
        return bool(await asyncio.to_thread(check)) if check else False

    def allows(self, chat_id: str) -> bool:
        """reply_chats always; with scope=private every private chat (not ads, not blocked)."""
        if chat_id in self.blocked:
            return False
        if chat_id in self.allowed:
            return True
        scope = self.config.scope
        if chat_id.endswith("@chatroom"):
            return scope == "all"
        return scope in ("private", "all") and self._person(chat_id)

    def _person(self, chat_id: str) -> bool:
        return (chat_id not in self.verified_accounts and self.native._private_chat(chat_id)
                and not chat_id.endswith(("@openim", "@stranger"))
                and chat_id != self.native.owner)

    def title(self, chat_id: str) -> str:
        if chat_id not in self.titles:
            try:
                self.titles[chat_id] = self.native.display_name(chat_id)
            except Exception:  # contacts db hiccup: fall back to the id
                return chat_id
        return self.titles[chat_id]

    # -- lifecycle ---------------------------------------------------------
    async def run(self, inbox: Inbox):
        initialized = False
        while not self.closed:
            try:
                async with self.ui:
                    await asyncio.to_thread(self.native.ensure_process)
                if not initialized:
                    async with self.ui:
                        await asyncio.to_thread(self._init_native)
                        await self._prime_history()
                        await self._backfill()
                    initialized = True
                await self._poll(inbox)
            except (NativeError, OSError, ValueError) as error:
                detail = f"{type(error).__name__}: {error}"
                if self.last_error != detail:
                    log.warning("微信连接待恢复，8 秒后重试: %s", detail)
                self.ready, self.last_error = False, detail
                await asyncio.sleep(8)
                continue
            if not self.ready:
                if self.last_error:
                    self.last_recovery = time.time()
                    log.info("微信连接已恢复")
                self.ready = True
                if restore := getattr(inbox, "restore_attention", None):
                    restore(self.name)
                if self.on_ready:
                    self.on_ready()
            self.last_poll, self.last_error = time.time(), ""
            await asyncio.sleep(max(0.5, self.config.poll_seconds))

    def _init_native(self):
        self._open_media()
        names = list(self.config.reply_chats)
        if not names and self.config.scope == "list":
            raise ValueError("在 config.toml 的 [wechat] reply_chats 里指定要参与的会话")
        self.allowed = set(self.native.resolve(names)) if names else set()
        blocked = list(self.config.blocklist)
        self.blocked = set(self.native.resolve(blocked)) if blocked else set()
        self.verified_accounts = self.native.verified_accounts()
        for chat in self.allowed:
            self.title(chat)
        saved = {}
        if self.cursor_path.exists():
            try:
                saved = json.loads(self.cursor_path.read_text())
                if not isinstance(saved, dict):
                    saved = {}
            except (OSError, json.JSONDecodeError):
                saved = {}
        # Baseline every chat in scope at its current last message: nothing old is replayed.
        self.initial_chats = []
        for row in self.native.session_list(500):
            if not self.allows(row.chat):
                continue
            if len(self.initial_chats) < 30:
                self.initial_chats.append(row.chat)
            cursor = saved.get(row.chat)
            if type(cursor) is not int or cursor < 0:
                # Unread messages from the other side are still waiting for an answer.
                waiting = row.unread if row.unread and row.sender != self.native.owner else 0
                cursor = max(0, row.local_id - waiting)
            self.cursors[row.chat] = min(cursor, row.local_id)
            if self.cursors[row.chat] == row.local_id:
                self.seen[row.chat] = (row.timestamp, row.local_id)
        self._save_cursors()
        log.info("wechat 已接入：%s 个会话在范围内（scope=%s），固定会话 %s",
                 len(self.cursors), self.config.scope, ", ".join(self.title(c) for c in self.allowed))

    async def _prime_history(self):
        if not self.store:
            return
        for chat in self.initial_chats:
            if self.store.recent((self.name, chat), 1):
                continue
            cursor = self.cursors.get(chat, 0)
            if cursor <= 0:
                continue
            try:
                messages = await asyncio.to_thread(self.native.history, chat, 20)
                await self._enrich(messages, live=False)
                added = self._sync_history(chat, cursor, messages)
                log.info("wechat 首次读取 %s 条历史: %s", added, self.title(chat))
            except Exception as error:     # best effort: never keeps the channel from starting
                log.warning("wechat 首次读取跳过 %s: %s", chat, error)

    async def _backfill(self):
        if not self.store or self.config.backfill <= 0:
            return
        for chat in sorted(self.allowed):
            if self.store.recent((self.name, chat), 1):
                continue
            cursor = self.cursors.get(chat, 0)
            if cursor <= 0:
                continue
            try:
                messages = await asyncio.to_thread(self.native.history, chat, self.config.backfill)
            except NativeError as error:
                log.warning("wechat 历史导入跳过 %s: %s", chat, error)
                continue
            # Only seed rows at or before the saved cursor: newer rows belong to
            # the live poll and must not be swallowed by the backfill.
            messages = [message for message in messages if message.local_id <= cursor]
            await self._enrich(messages, live=False)
            for message in messages:
                message.is_group = chat.endswith("@chatroom")
                sender = self._sender_name(message)
                self.store.add(to_event(message, 
                    self.name, self.native.owner, self.title(chat),
                    self.agent.owner_name, sender_name=sender))
            log.info("wechat 导入 %s 条历史: %s", len(messages), chat)
        self._save_cursors()

    async def close(self):
        self.closed = True
        for task in list(self.follow_ups.values()):
            task.cancel()
        self.native.close()

    # -- receiving ---------------------------------------------------------
    async def _poll(self, inbox: Inbox):
        self.focused = await self._owner_active()
        if self.focused:
            # The owner is on WeChat themselves: the agent keeps its hands off.
            # Typing a reply there produces an owner message, which starts the
            # full takeover of that chat.
            mind = getattr(inbox, "mind", None)
            if mind is not None:
                mind.owner_present(60 * self.config.focus_hold_minutes)
            else:
                for chat in self.allowed:
                    inbox.owner_typing((self.name, chat), self.config.focus_hold_minutes)
            return
        self.verified_accounts = await asyncio.to_thread(self.native.verified_accounts)
        rows = await asyncio.to_thread(self.native.session_list, 300)
        now = time.time()
        for row in rows:
            chat = row.chat
            if not self.allows(chat):
                continue
            cursor = self.cursors.get(chat)
            if cursor is None:
                # A chat that just entered the list (or scope): only its unread tail is new.
                cursor = max(0, row.local_id - max(1, row.unread))
                self.cursors[chat] = cursor
            if row.local_id <= cursor:
                self.seen[chat] = (row.timestamp, row.local_id)
                continue
            if self.seen.get(chat) == (row.timestamp, row.local_id) and chat not in self.failures:
                continue
            fails, retry_at = self.failures.get(chat, (0, 0.0))
            if now < retry_at:
                continue
            async with self.ui:
                try:
                    messages = await asyncio.to_thread(self.native.read_new, chat, cursor, 100)
                    if chat not in self.synced:
                        # First look at this chat in this run: mirror what the client has
                        # loaded, so the transcript matches WeChat. Recorded, not answered.
                        try:
                            loaded = await asyncio.to_thread(self.native.history, chat, 200)
                        except NativeError:
                            loaded = []
                        await self._enrich(loaded, live=False)
                        self._sync_history(chat, cursor, loaded)
                except NativeError as error:
                    fails += 1
                    log.warning("wechat 读取 %s 失败（第 %s 次）: %s", self.title(chat), fails, error)
                    # Never skip unread messages: keep retrying, backing off up to 2 minutes.
                    self.failures[chat] = (fails, now + min(120, 15 * fails))
                    continue
            self.failures.pop(chat, None)
            if not messages:
                # The session row can land a moment before the native message model.
                # Keep the cursor so the next ticks retry; give up on a row type the
                # reader does not know, or after a few empty looks.
                tries = self.empty_reads.get(chat, (0, 0))
                tries = (tries[0] + 1 if tries[1] == row.local_id else 1, row.local_id)
                self.empty_reads[chat] = tries
                if (row.msg_type & 0xFFFF) not in TYPE_KINDS or tries[0] >= 6:
                    self.empty_reads.pop(chat, None)
                    self.cursors[chat] = row.local_id
                    self._save_cursors()
                    self.seen[chat] = (row.timestamp, row.local_id)
                continue
            self.empty_reads.pop(chat, None)
            messages = await self._transcribe(chat, messages)
            await self._enrich(messages)
            for message in messages:
                message.is_group = chat.endswith("@chatroom")
                sender = self._sender_name(message)
                event = to_event(message, 
                    self.name, self.native.owner, self.title(chat),
                    self.agent.owner_name, sender_name=sender,
                    agent_ids=self.agent_ids.get(chat))
                log.info("wechat 收到 %s id=%s outgoing=%s", self.title(chat), message.local_id, event.outgoing)
                inbox.receive(event)
                self.cursors[chat] = max(self.cursors.get(chat, 0), message.local_id)
                if event.by_agent:
                    self.agent_ids.setdefault(chat, set()).discard(message.local_id)
            self.seen[chat] = (row.timestamp, row.local_id)
            self._prune_agent_ids(chat)
            self._save_cursors()

    async def _transcribe(self, chat: str, messages: list) -> list:
        """Voice messages without WeChat's transcript: click "Convert to text" and wait for it."""
        if not getattr(self.config, "voice_transcribe", False):
            return messages
        result = []
        for message in messages:
            if (message.kind == "voice" and not message.text and message.sender != self.native.owner
                    and not await self._owner_active()):
                try:
                    async with self.ui:
                        text = await asyncio.to_thread(self.native.transcribe, chat, message.local_id)
                except NativeError as error:
                    log.info("wechat 语音 %s/%s 转文字失败：%s", self.title(chat), message.local_id, error)
                    text = ""
                if text:
                    message = dataclasses.replace(message, text=text)
            result.append(message)
        return result

    # -- sending -----------------------------------------------------------
    rich_reply = True       # hub.deliver may pass quote / mentions

    async def _send_chunk(self, target: Message, chunk: str, sent: int, seen_id: int | None,
                          quote: int | None = None, mentions: list[str] | tuple[str, ...] = ()):
        for attempt in range(2):
            try:
                options = {"seen_id": seen_id} if seen_id is not None else {}
                if mentions:
                    options["mentions"] = list(mentions)
                if quote is not None:
                    options["quote"] = quote
                receipt = await asyncio.to_thread(self.native.send, target.chat_id, chunk, **options)
            except StaleReply as error:
                raise DeliveryError(str(error), code="stale_reply", sent=sent) from error
            except NativeError as error:
                detail = str(error)
                if quote is not None and "不在聊天窗口的可见范围" in detail:
                    log.info("wechat: 要引用的消息 %s 已经不在屏幕上，改为直接回复", quote)
                    quote = None
                    continue
                if "群里没有叫" in detail or "对应好几个人" in detail or "只有群聊里能 @" in detail:
                    raise DeliveryError(f"@ 没找到人：{detail}；换个名字或去掉 mention 再发",
                                        code="mention", sent=sent) from error
                if "A draft or other sendable content is already present" in detail:
                    raise DeliveryError("微信输入框已有草稿，原草稿已保留", code="draft", sent=sent) from error
                if "无法唯一定位微信聊天输入框" in detail:
                    if attempt == 0 and not await self._owner_active():
                        log.warning("微信输入框暂不可用，重新定位一次")
                        await asyncio.sleep(0.6)
                        continue
                    raise DeliveryError("重试后仍无法定位微信输入框", code="editor", sent=sent) from error
                if "微信在前台" in detail:
                    raise DeliveryError("微信在前台，发送已暂停", code="foreground", sent=sent) from error
                raise DeliveryError(detail, code="unconfirmed", sent=sent) from error
            if receipt.confirmed and receipt.native and receipt.local_id:
                return receipt
            raise DeliveryError("微信未返回与发送内容匹配的回执，请核对聊天记录",
                                code="unconfirmed", sent=sent)

    async def send_reply(self, target: Message, text: str, *, fresh: bool = True, quote: bool = False,
                         mentions: list[str] | tuple[str, ...] = ()) -> Message:
        """fresh: refuse if someone wrote after `target`; False sends regardless (decided already).
        quote: reply to `target` itself (WeChat's quote); mentions: names/wxids to @ (groups)."""
        seen_id = int(target.msg_id) if fresh and target.msg_id.isdecimal() else None
        return await self.send(target, text, seen_id=seen_id, quote=quote, mentions=mentions)

    async def send(self, target: Message, text: str, by_agent: bool = True, *, seen_id: int | None = None,
                   quote: bool = False, mentions: list[str] | tuple[str, ...] = ()) -> Message:
        if not self.allows(target.chat_id):
            raise ValueError("WeChat 会话不在回复范围内")
        from ..smileys import outgoing
        chunks = chunk_text(outgoing(text))
        if not chunks:
            raise ValueError("空的微信回复")
        # Let the owner keep using WeChat without holding this chat for minutes.
        for _ in range(4):
            if not await self._owner_active():
                break
            await asyncio.sleep(1)
        else:
            raise DeliveryError("微信仍在前台，发送已暂停", code="foreground")
        async with self.ui:
            sent = 0
            for chunk in chunks:
                first = sent == 0
                receipt = await self._send_chunk(
                    target, chunk, sent, seen_id,
                    quote=int(target.msg_id) if first and quote and target.msg_id.isdecimal() else None,
                    mentions=mentions if first else ())
                event = dataclasses.replace(
                    target, msg_id=str(receipt.local_id), sender_id=self.native.owner,
                    sender_name=self.agent.owner_name, text=chunk, ts=receipt.timestamp or time.time(),
                    outgoing=True, by_agent=by_agent, mentions_me=False, reply_to_me=False,
                    kind="text", quote="", media="", chat_title=self.title(target.chat_id))
                if self.store:
                    self.store.add(event)
                # The receive cursor is advanced by the poller. Advancing it
                # from an outgoing receipt could skip a racing incoming row.
                if by_agent:
                    self.agent_ids.setdefault(target.chat_id, set()).add(receipt.local_id)
                sent += 1
        return event

    async def send_image_reply(self, target: Message, path: str, caption: str = "") -> Message:
        seen_id = int(target.msg_id) if target.msg_id.isdecimal() else None
        return await self.send_image(target, path, caption=caption, seen_id=seen_id)

    async def send_image(self, target: Message, path, by_agent: bool = True, caption: str = "",
                         *, seen_id: int | None = None) -> Message:
        """Send a local picture. It is copied into WeChat's own data folder first,
        which the (sandboxed) client can always read."""
        import hashlib
        import shutil
        if not self.allows(target.chat_id):
            raise ValueError("WeChat 会话不在回复范围内")
        source = Path(path).expanduser()
        if not source.is_file():
            raise ValueError(f"找不到图片 {source}")
        outbox = self.native.storage.parent.parent / "twin-outbox"   # the instance's xwechat_files
        outbox.mkdir(parents=True, exist_ok=True)
        digest = hashlib.md5(source.read_bytes()).hexdigest()
        kind = _picture_format(source)
        if kind in _PASTEABLE:
            staged = outbox / f"{digest}{_PASTEABLE[kind]}"
            if not staged.exists():
                shutil.copyfile(source, staged)
        else:
            # WeChat only pastes jpg/png/gif as a picture; anything else (webp…) arrives as a file.
            staged = await asyncio.to_thread(_convert_picture, source, outbox / digest)
        for _ in range(4):
            if not await self._owner_active():
                break
            await asyncio.sleep(1)
        else:
            raise DeliveryError("微信仍在前台，发送已暂停", code="foreground")
        async with self.ui:
            try:
                options = {"seen_id": seen_id} if seen_id is not None else {}
                receipt = await asyncio.to_thread(self.native.send_image, target.chat_id, staged, **options)
            except StaleReply as error:
                raise DeliveryError(str(error), code="stale_reply") from error
            except NativeError as error:
                detail = str(error)
                if "A draft or other sendable content is already present" in detail:
                    raise DeliveryError("微信输入框已有草稿，原草稿已保留", code="draft") from error
                if "微信在前台" in detail:
                    raise DeliveryError("微信在前台，发送已暂停", code="foreground") from error
                raise DeliveryError(detail, code="unconfirmed") from error
            if not (receipt.confirmed and receipt.local_id):
                raise DeliveryError("微信未返回图片消息的回执，请核对聊天记录", code="unconfirmed")
            if not caption and self.vision:
                caption = self.vision._load().get(f"image:{source.name}", "") or \
                    self.vision._load().get(f"sticker:{source.name}", "")
            event = dataclasses.replace(
                target, msg_id=str(receipt.local_id), sender_id=self.native.owner,
                sender_name=self.agent.owner_name, text=caption, ts=receipt.timestamp or time.time(),
                outgoing=True, by_agent=by_agent, mentions_me=False, reply_to_me=False,
                kind="image", quote="", media=str(source), chat_title=self.title(target.chat_id))
            if self.store:
                self.store.add(event)
            if by_agent:
                self.agent_ids.setdefault(target.chat_id, set()).add(receipt.local_id)
        return event

    def _sender_name(self, message) -> str | None:
        """Group members: the owner's remark/contact name if known, else their group nickname."""
        if not message.is_group:
            return None
        known = self.native.display_name(message.sender)
        return known if known != message.sender else (message.sender_name or known)

    # -- media -------------------------------------------------------------
    async def _enrich(self, messages, live: bool = True):
        """Fill in what pictures, stickers and videos show (and quotes of them).

        Live messages get decoded and described; history only uses what was
        described before, so syncing a chat never costs model calls.
        """
        if not self.media:
            return
        jobs = [m for m in messages if m.kind in ("image", "sticker", "video")]
        if live and jobs:
            gate = asyncio.Semaphore(3)

            async def one(message):
                async with gate:
                    try:
                        await self._describe(message)
                    except Exception as error:   # never lose the message over its picture
                        log.warning("wechat 媒体处理失败 id=%s: %s", message.local_id, error)
            await asyncio.gather(*(one(m) for m in jobs))
        elif jobs and self.vision:
            for message in jobs:
                name = (f"{message.media_md5}.jpg" if message.kind == "image" else
                        f"{message.media_md5}_v.jpg" if message.kind == "video" else
                        f"{self._sticker_md5(message)}.jpg")
                if found := self.vision._load().get(f"{message.kind}:{name}"):
                    message.text = message.text or found
        for message in messages:
            if message.uuid and message.text:
                self.media_text[message.uuid] = message.text
                if live and self.vision:
                    self.vision.put(f"uuid:{message.uuid}", message.text)
        from ..events import render
        for message in messages:
            if message.svrid and message.kind != "text" and message.text:
                self.by_svrid[message.svrid] = render(message.kind, message.text, 300)
        if len(self.by_svrid) > 20000:
            for key in list(self.by_svrid)[:5000]:
                del self.by_svrid[key]
        for message in messages:
            # A quote names its original by server id: show what that message was
            # (voice transcript, picture, forwarded history) instead of "[语音]".
            original = self.by_svrid.get(message.quote_svrid) if message.quote_svrid else None
            if original and message.quote:
                name, _, _ = message.quote.partition(": ")
                message.quote = f"{name}: {original}"[:300]
                continue
            if message.quote and (message.quote_uuid or message.quote_md5):
                seen = self.media_text.get(message.quote_uuid, "")
                if not seen and message.quote_uuid and self.vision:
                    seen = self.vision._load().get(f"uuid:{message.quote_uuid}", "")
                if not seen and message.quote_md5 and self.vision:
                    seen = self.vision._load().get(f"sticker:{message.quote_md5}.jpg", "")
                if seen:
                    name, _, label = message.quote.partition(": ")
                    message.quote = f"{name}: {label.rstrip(']')}：{seen}]"[:300]

    @staticmethod
    def _sticker_md5(message) -> str:
        info = parse_sticker(message.sticker) if message.sticker else None
        return info.md5 if info else message.media_md5

    async def _describe(self, message):
        path, note = None, ""
        if message.kind == "image" and message.media_md5:
            path, quality = await asyncio.to_thread(
                self.media.image, message.chat, message.media_md5, message.timestamp_ms, 6.0)
            note = "（只拿到缩略图）" if quality == "thumb" else ""
            if quality != "hd" and quality != "normal":
                # Not downloaded yet, only the thumbnail, or the key was mid-rotation:
                # wait for the client to finish and read it then.
                self._follow_up(message, have_thumb=quality == "thumb")
        elif message.kind == "video" and message.media_md5:
            path = await asyncio.to_thread(self.media.video, message.media_md5, message.timestamp_ms)
        elif message.kind == "sticker":
            info = parse_sticker(message.sticker) if message.sticker else None
            if info:
                path = await asyncio.to_thread(self.media.sticker, info, self.config.sticker_download)
                if info.desc and not message.text:
                    message.text = info.desc
        if not path:
            return
        message.media = str(path)
        if self.vision:
            seen = await self.vision.describe(path, message.kind)
            if seen:
                caption = message.text if message.kind == "sticker" and message.text else ""
                message.text = (f"{seen}（配字：{caption}）" if caption and caption not in seen else seen) + note

    FOLLOW_UP_DELAYS = (10, 30, 90, 300, 900)

    def _follow_up(self, message, have_thumb: bool):
        key = (message.chat, message.local_id)
        if key in self.follow_ups or self.closed:
            return
        try:
            task = asyncio.get_running_loop().create_task(self._image_later(message, have_thumb))
        except RuntimeError:
            return
        self.follow_ups[key] = task
        task.add_done_callback(lambda _t: self.follow_ups.pop(key, None))

    async def _image_later(self, message, have_thumb: bool):
        """Re-read a picture the client finished downloading after the message arrived."""
        for delay in self.FOLLOW_UP_DELAYS:
            await asyncio.sleep(delay)
            if self.closed:
                return
            try:
                path, quality = await asyncio.to_thread(
                    self.media.image, message.chat, message.media_md5, message.timestamp_ms, 0.0)
            except Exception as error:
                log.warning("wechat 图片补读失败 id=%s: %s", message.local_id, error)
                continue
            if not path or (quality == "thumb" and have_thumb):
                continue
            text = ""
            if self.vision:
                text = await self.vision.describe(path, "image") or ""
                if text and quality == "thumb":
                    text += "（只拿到缩略图）"
            if text:
                if message.uuid:
                    self.media_text[message.uuid] = text
                    self.vision.put(f"uuid:{message.uuid}", text)
                if message.svrid:
                    from ..events import render
                    self.by_svrid[message.svrid] = render("image", text, 300)
            if self.store:
                self.store.update_media((self.name, message.chat), str(message.local_id), str(path), text)
            log.info("wechat 图片补上了 %s id=%s (%s)", self.title(message.chat), message.local_id, quality)
            if quality != "thumb":
                return
            have_thumb = True

    def _sync_history(self, chat: str, cursor: int, rows):
        if not self.store:
            return 0
        added = 0
        markers = self.agent.foreign_ai_markers
        for row in rows:
            if row.local_id > cursor:
                continue
            row.is_group = chat.endswith("@chatroom")
            event = to_event(row, self.name, self.native.owner, self.title(chat), self.agent.owner_name,
                                   sender_name=self._sender_name(row), agent_ids=self.agent_ids.get(chat))
            if event.outgoing and not event.by_agent and markers and any(x in event.text for x in markers):
                event = dataclasses.replace(event, by_agent=True)
            added += self.store.add(event)
        self.synced.add(chat)
        return added

    async def sync_loaded(self, chat: str) -> dict:
        """Store every message the client has loaded for this chat (scroll up in WeChat to load more)."""
        if not self.store:
            raise ValueError("没有消息库")
        cursor = self.cursors.get(chat, 0)
        async with self.ui:
            loaded = await asyncio.to_thread(self.native.history, chat, 5000)
        await self._enrich(loaded, live=False)
        # Rows after the cursor are still the live poll's to deliver.
        added = self._sync_history(chat, cursor or max((m.local_id for m in loaded), default=0), loaded)
        oldest = min((m.timestamp_ms for m in loaded if m.timestamp_ms), default=0)
        log.info("wechat 同步已加载历史 %s: 加载 %s 条，新增 %s 条", self.title(chat), len(loaded), added)
        return {"loaded": len(loaded), "added": added, "oldest": oldest / 1000 if oldest else None}

    def status(self) -> dict:
        return {"ready": self.ready, "focused": self.focused, "last_poll": self.last_poll,
                "error": self.last_error, "last_recovery": self.last_recovery,
                "instance": getattr(getattr(self.native, "instance", None), "label", "host"), "chats": [{"chat": c, "title": self.titles.get(c, c)}
                                                    for c in sorted(self.allowed)],
                "configured": list(self.config.reply_chats), "poll_seconds": self.config.poll_seconds,
                "scope": self.config.scope, "watching": len(self.cursors),
                "unreadable": {self.title(c): n for c, (n, _) in self.failures.items()}}

    def _save_cursors(self):
        payload = {chat: int(value) for chat, value in self.cursors.items()}
        tmp = self.cursor_path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(payload))
            tmp.replace(self.cursor_path)
        except OSError as error:
            log.warning("wechat 游标保存失败: %s", error)

    def _prune_agent_ids(self, chat: str):
        ids = self.agent_ids.get(chat)
        if ids:
            cursor = self.cursors.get(chat, 0)
            self.agent_ids[chat] = {value for value in ids if value > cursor}
