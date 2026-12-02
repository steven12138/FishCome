"""High-level bot API, modelled on Wechaty (events, Contact/Room/Message, FileBox)
with itchat-style conveniences (``msg_register``, ``search_friends``, ``send``).

    from wxkit import Bot, MessageType

    bot = Bot("sandbox:agent")            # or "host"; one Bot per account (itchat's new_instance)

    @bot.on("scan")
    def scan(qrcode, status, data):       # qrcode is the payload URL; data.ascii() / data.png()
        print(data.ascii())

    @bot.on("message")
    async def message(msg):
        if msg.self():
            return
        if msg.text() == "ding":
            await msg.say("dong")
        if msg.type() == MessageType.Image:
            box = await msg.to_image().hd()
            box.to_file("/tmp/" + box.name)

    @bot.msg_register(MessageType.Text, is_group_chat=True)   # itchat: return a reply
    def group(msg):
        return "收到" if msg.mention_self() else None

    bot.run()        # or: await bot.start() ... await bot.stop()

Each Bot attaches to an already running client (``wxkit sandbox start`` keeps
one alive independently); starting or stopping a Bot never starts or stops
WeChat.  Only one process should drive a client at a time.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import inspect
import json
import logging
import mimetypes
import shutil
import time
from datetime import datetime
from enum import IntEnum
from pathlib import Path
from typing import Any, Callable

from .errors import DeliveryError, NativeError
from .instance import Instance, wxkit_home
from .media import MediaStore, parse_sticker, video_files
from .native import WeChatNative
from .parse import TYPE_KINDS, NativeMessage
from .qr import LoginQR, LoginWatcher, ScanStatus

log = logging.getLogger(__name__)

MAX_TEXT = 150            # what one native send accepts


class MessageType(IntEnum):
    """Wechaty's message types (plus System)."""
    Unknown = 0
    Attachment = 1
    Audio = 2
    Contact = 3
    ChatHistory = 4
    Emoticon = 5
    Image = 6
    Text = 7
    Location = 8
    MiniProgram = 9
    GroupNote = 10
    Transfer = 11
    RedEnvelope = 12
    Recalled = 13
    Url = 14
    Video = 15
    Post = 16
    System = 17


KIND_TYPES = {
    "text": MessageType.Text, "image": MessageType.Image, "voice": MessageType.Audio,
    "video": MessageType.Video, "sticker": MessageType.Emoticon, "card": MessageType.Contact,
    "location": MessageType.Location, "link": MessageType.Url, "music": MessageType.Url,
    "file": MessageType.Attachment, "record": MessageType.ChatHistory, "app": MessageType.MiniProgram,
    "transfer": MessageType.Transfer, "redpacket": MessageType.RedEnvelope, "channels": MessageType.Post,
    "system": MessageType.System, "pat": MessageType.System, "call": MessageType.Unknown,
}

# itchat's content constants -> message types (msg_register accepts either)
TEXT, PICTURE, RECORDING, ATTACHMENT, VIDEO, MAP, CARD, NOTE, SHARING = (
    "Text", "Picture", "Recording", "Attachment", "Video", "Map", "Card", "Note", "Sharing")
ITCHAT_TYPES = {
    TEXT: {MessageType.Text}, PICTURE: {MessageType.Image, MessageType.Emoticon},
    RECORDING: {MessageType.Audio}, ATTACHMENT: {MessageType.Attachment}, VIDEO: {MessageType.Video},
    MAP: {MessageType.Location}, CARD: {MessageType.Contact},
    NOTE: {MessageType.System, MessageType.Recalled, MessageType.Transfer, MessageType.RedEnvelope},
    SHARING: {MessageType.Url, MessageType.MiniProgram, MessageType.ChatHistory, MessageType.Post},
}


class ContactType(IntEnum):
    Unknown = 0
    Personal = 1
    Official = 2


# ---------------------------------------------------------------------------
# FileBox


class FileBox:
    """A file to send or a file received (Wechaty's FileBox)."""

    def __init__(self, name: str, *, path: Path | None = None, data: bytes | None = None,
                 mimetype: str | None = None):
        self.name = name
        self.path = Path(path) if path else None
        self._data = data
        self.mimetype = mimetype or mimetypes.guess_type(name)[0] or "application/octet-stream"

    @classmethod
    def from_file(cls, path: str | Path, name: str | None = None) -> "FileBox":
        path = Path(path).expanduser()
        if not path.is_file():
            raise FileNotFoundError(path)
        return cls(name or path.name, path=path)

    @classmethod
    def from_bytes(cls, data: bytes, name: str) -> "FileBox":
        return cls(name, data=data)

    @classmethod
    def from_url(cls, url: str, name: str | None = None) -> "FileBox":
        import httpx
        response = httpx.get(url, timeout=30, follow_redirects=True)
        response.raise_for_status()
        return cls(name or Path(url.split("?")[0]).name or "download", data=response.content)

    def to_bytes(self) -> bytes:
        if self._data is None:
            self._data = self.path.read_bytes() if self.path else b""
        return self._data

    def to_file(self, path: str | Path | None = None, overwrite: bool = False) -> Path:
        out = Path(path or self.name).expanduser()
        if out.is_dir():
            out = out / self.name
        if out.exists() and not overwrite:
            raise FileExistsError(out)
        out.parent.mkdir(parents=True, exist_ok=True)
        if self.path and self._data is None:
            shutil.copyfile(self.path, out)
        else:
            out.write_bytes(self.to_bytes())
        return out

    def __repr__(self):
        return f"FileBox({self.name!r}, {self.mimetype})"


# ---------------------------------------------------------------------------
# Contacts and rooms


class Contact:
    def __init__(self, bot: "Bot", id: str):
        self.bot = bot
        self.id = id

    def _info(self) -> dict:
        try:
            return self.bot.native.contacts().get(self.id, {})
        except NativeError:
            return {}

    def name(self) -> str:
        """Nickname (Wechaty: name()); falls back to the remark, then the id."""
        if self.id == "filehelper":
            return "文件传输助手"
        info = self._info()
        return info.get("nick") or info.get("remark") or self.id

    def alias(self) -> str:
        """The remark the logged-in account set for this contact."""
        return self._info().get("remark", "")

    def display_name(self) -> str:
        return self.alias() or self.name()

    def type(self) -> ContactType:
        if self.id.startswith("gh_") or self.id in self.bot._verified:
            return ContactType.Official
        return ContactType.Personal if self.id else ContactType.Unknown

    def self(self) -> bool:
        return self.id == self.bot.owner

    async def say(self, something: "str | FileBox") -> "Message | None":
        return await self.bot.say(self.id, something)

    # itchat
    async def send(self, something: "str | FileBox"):
        return await self.say(something)

    def __eq__(self, other):
        return isinstance(other, Contact) and other.id == self.id

    def __hash__(self):
        return hash(self.id)

    def __repr__(self):
        return f"Contact({self.id!r}, {self.display_name()!r})"


class Room(Contact):
    def topic(self) -> str:
        return self.alias() or self._info().get("nick") or self.id

    def name(self) -> str:
        return self.topic()

    def type(self) -> ContactType:
        return ContactType.Unknown

    async def say(self, something: "str | FileBox", *mentions: "Contact | str") -> "Message | None":
        """wechaty's room.say(text, ...mentionList): real @ mentions (the members are notified).
        A mention is a Contact, a wxid, or a name as the @ list finds it (group nickname, remark,
        nickname, pinyin)."""
        ids = [m.id if isinstance(m, Contact) else m for m in mentions]
        return await self.bot.say(self.id, something, mentions=ids)

    async def member_all(self, query: str | None = None) -> list[Contact]:
        """wechaty's room.memberAll(query): every member, or the matches for a name, best first."""
        native = self.bot.native
        if query:
            found = await asyncio.to_thread(native.find_member, self.id, query)
        else:
            found = await asyncio.to_thread(native.members, self.id)
        return [Contact(self.bot, m["username"]) for m in found]

    async def member(self, query: str) -> Contact | None:
        """wechaty's room.member(query): the one member a name points to (None if none or several)."""
        try:
            return Contact(self.bot, await asyncio.to_thread(self.bot.native.resolve_member, self.id, query))
        except NativeError:
            return None

    memberAll = member_all

    def __repr__(self):
        return f"Room({self.id!r}, {self.topic()!r})"


class _Finder:
    """``bot.Contact`` / ``bot.Room``: Wechaty-style find / find_all."""

    def __init__(self, bot: "Bot", rooms: bool):
        self.bot, self.rooms = bot, rooms

    def _all(self) -> list[Contact]:
        contacts = self.bot.native.contacts()
        make = (lambda i: Room(self.bot, i)) if self.rooms else (lambda i: Contact(self.bot, i))
        return [make(i) for i in contacts if i.endswith("@chatroom") == self.rooms]

    async def find_all(self, query: str | dict | None = None, **filters) -> list[Contact]:
        if isinstance(query, str):
            filters = {"topic" if self.rooms else "name": query}
        elif isinstance(query, dict):
            filters = {**query, **filters}
        items = await asyncio.to_thread(self._all)
        if not filters:
            return items

        def matches(item: Contact) -> bool:
            for key, want in filters.items():
                value = {"id": item.id, "name": item.name(), "alias": item.alias(),
                         "topic": item.name()}.get(key, "")
                if hasattr(want, "search"):
                    if not want.search(value or ""):
                        return False
                elif value != want:
                    return False
            return True
        return [item for item in items if matches(item)]

    async def find(self, query: str | dict | None = None, **filters) -> Contact | None:
        if isinstance(query, str) and not filters:
            # name, alias or id, like the bot's general resolver
            found = await self.bot.find(query)
            return found if found and isinstance(found, Room) == self.rooms else None
        items = await self.find_all(query, **filters)
        return items[0] if items else None


# ---------------------------------------------------------------------------
# Messages


class Image:
    """``msg.to_image()``: the picture at three qualities (Wechaty's Image)."""

    def __init__(self, message: "Message"):
        self.message = message

    async def _box(self, quality: str) -> FileBox:
        m = self.message.raw
        media = self.message.bot.media
        if media is None or not m.media_md5:
            raise NativeError("这条消息没有可读取的本地图片")
        data, got = await asyncio.to_thread(media.image_original, m.chat, m.media_md5, m.timestamp_ms, quality)
        if data is None:
            raise NativeError("图片还没下载到本地或密钥暂不可用，稍后再试")
        ext = ".png" if data.startswith(b"\x89PNG") else ".gif" if data.startswith(b"GIF8") else \
            ".webp" if data.startswith(b"RIFF") else ".jpg"
        return FileBox.from_bytes(data, f"{m.media_md5}{'_t' if got == 'thumb' else ''}{ext}")

    async def thumbnail(self) -> FileBox:
        return await self._box("thumb")

    async def hd(self) -> FileBox:
        return await self._box("hd")

    async def artwork(self) -> FileBox:
        return await self._box("hd")


@dataclasses.dataclass
class Quote:
    talker_id: str
    text: str            # "name: content" as WeChat shows it


class Message:
    def __init__(self, bot: "Bot", raw: NativeMessage):
        self.bot = bot
        self.raw = raw
        self.id = str(raw.local_id)

    # -- Wechaty accessors ----------------------------------------------------
    def talker(self) -> Contact:
        return Contact(self.bot, self.raw.sender)

    def room(self) -> Room | None:
        return Room(self.bot, self.raw.chat) if self.raw.chat.endswith("@chatroom") else None

    def listener(self) -> Contact | None:
        """The other side of a private chat (None in rooms)."""
        if self.room():
            return None
        return Contact(self.bot, self.raw.chat if self.self() else self.bot.owner)

    def conversation(self) -> Contact:
        return self.room() or Contact(self.bot, self.raw.chat)

    def text(self) -> str:
        return self.raw.text

    def type(self) -> MessageType:
        return KIND_TYPES.get(self.raw.kind, MessageType.Unknown)

    def self(self) -> bool:
        return bool(self.bot.owner) and self.raw.sender == self.bot.owner

    def mention_self(self) -> bool:
        return self.raw.mentions_me

    def quote(self) -> Quote | None:
        return Quote(self.raw.quote_sender, self.raw.quote) if self.raw.quote else None

    def date(self) -> datetime:
        return datetime.fromtimestamp(self.raw.timestamp_ms / 1000 if self.raw.timestamp_ms else time.time())

    def age(self) -> float:
        return max(0.0, time.time() - self.date().timestamp())

    async def say(self, something: "str | FileBox") -> "Message | None":
        return await self.bot.say(self.raw.chat, something)

    reply = say

    async def reply_quote(self, text: str, *mentions: "Contact | str") -> "Message | None":
        """Reply to this message with it quoted above the text (right-click → Quote), optionally
        @-ing group members. The message must still be on screen in the chat."""
        ids = [m.id if isinstance(m, Contact) else m for m in mentions]
        return await self.bot.say(self.raw.chat, text, mentions=ids, quote=self.raw.local_id)

    async def to_text(self) -> str:
        """A voice message's transcript (clicks "Convert to text" in the client if needed)."""
        if self.type() != MessageType.Audio:
            raise TypeError(f"{self.type().name} 消息不是语音")
        if not self.raw.text:
            text = await self.bot.transcribe(self.raw.chat, self.raw.local_id)
            if text:
                self.raw = dataclasses.replace(self.raw, text=text)
        return self.raw.text

    def to_image(self) -> Image:
        if self.type() != MessageType.Image:
            raise TypeError("不是图片消息")
        return Image(self)

    async def to_file_box(self) -> FileBox:
        """Images, videos, stickers and file attachments as a FileBox."""
        m, media = self.raw, self.bot.media
        if media is None:
            raise NativeError("没有登录的账号目录")
        kind = self.type()
        if kind == MessageType.Image:
            return await self.to_image().hd()
        if kind == MessageType.Video:
            mp4, thumb = await asyncio.to_thread(video_files, media.storage, m.media_md5, m.timestamp_ms)
            if mp4:
                return FileBox.from_file(mp4)
            if thumb:
                return FileBox.from_file(thumb, f"{m.media_md5}_thumb.jpg")
            raise NativeError("视频还没下载到本地")
        if kind == MessageType.Emoticon:
            info = parse_sticker(m.sticker) if m.sticker else None
            path = await asyncio.to_thread(media.sticker, info, self.bot.sticker_download) if info else None
            if path:
                return FileBox.from_file(path)
            raise NativeError("表情没有缓存（Bot(sticker_download=True) 允许从微信 CDN 下载）")
        if kind == MessageType.Attachment:
            title = m.text.split("] ", 1)[-1].strip()
            folder = media.storage.parent / "msg/file"
            matches = sorted(folder.glob(f"*/{title}"), key=lambda p: p.stat().st_mtime, reverse=True) if title else []
            if matches:
                return FileBox.from_file(matches[0])
            raise NativeError("文件还没下载到本地（在微信里点开下载后再试）")
        raise TypeError(f"{kind.name} 消息没有文件")

    # itchat
    async def download(self, path: str | Path | None = None):
        box = await self.to_file_box()
        return box.to_file(path, overwrite=True) if path else box.to_bytes()

    @property
    def user(self) -> Contact:
        return self.conversation()

    def to_dict(self) -> dict:
        m = self.raw
        return {
            "id": self.id, "chat": m.chat, "room": m.chat if m.chat.endswith("@chatroom") else None,
            "talker": m.sender, "talker_name": m.sender_name or self.bot.display_name(m.sender),
            "self": self.self(), "type": self.type().name, "kind": m.kind, "text": m.text,
            "mention_self": m.mentions_me, "quote": m.quote or None, "quote_talker": m.quote_sender or None,
            "timestamp": (m.timestamp_ms or 0) / 1000, "media_md5": m.media_md5 or None,
        }

    def __repr__(self):
        return f"Message({self.id}, {self.raw.chat}, {self.type().name}, {self.text()[:30]!r})"


# ---------------------------------------------------------------------------
# Bot


EVENTS = ("scan", "login", "logout", "ready", "message", "error", "heartbeat")


class Bot:
    def __init__(self, instance: Instance | str = "host", *, name: str | None = None,
                 state_dir: str | Path | None = None, poll_seconds: float = 1.5,
                 replay_unread: bool = True, sticker_download: bool = False,
                 transcribe_voice: bool | None = None, native: WeChatNative | None = None):
        self.instance = instance if isinstance(instance, Instance) else Instance.parse(instance)
        self.name = name or self.instance.label.replace(":", "-")
        self.state_dir = Path(state_dir or wxkit_home() / "bots" / self.name)
        self.native = native or WeChatNative(self.instance, self.state_dir / "native.json")
        self.poll_seconds = poll_seconds
        self.replay_unread = replay_unread
        self.sticker_download = sticker_download
        # WeChat's own "Convert to text" under voice messages: it opens that chat in the
        # client, so by default only for a sandbox (the agent's own window).
        self.transcribe_voice = (not self.instance.is_host) if transcribe_voice is None else transcribe_voice
        self.media: MediaStore | None = None
        self.Contact = _Finder(self, rooms=False)
        self.Room = _Finder(self, rooms=True)
        self._handlers: dict[str, list[Callable]] = {name: [] for name in EVENTS}
        self._registered: list[tuple[set[MessageType] | None, bool, bool, bool, Callable]] = []
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._stopping = False
        self._logged_in = False
        self._account: str | None = None
        self._verified: set[str] = set()
        self.cursors: dict[str, int] = {}
        self._failures: dict[str, tuple[int, float]] = {}
        self._empty: dict[str, tuple[int, int]] = {}
        self.login_state: LoginQR = LoginQR(ScanStatus.Unknown)

    # -- events ----------------------------------------------------------------
    def on(self, event: str, handler: Callable | None = None):
        """``bot.on("message", fn)`` (chainable) or ``@bot.on("message")``."""
        if event not in self._handlers:
            raise ValueError(f"未知事件 {event}；可用：{', '.join(EVENTS)}")
        if handler is None:
            def decorate(fn):
                self._handlers[event].append(fn)
                return fn
            return decorate
        self._handlers[event].append(handler)
        return self

    def msg_register(self, msg_type=None, is_friend_chat: bool = False, is_group_chat: bool = False,
                     is_mp_chat: bool = False):
        """itchat-style: handlers get matching messages; a returned str/FileBox is sent back.

        Without any ``is_*`` flag a handler covers private chats (as in itchat).
        Later registrations win; the first matching handler handles a message.
        """
        types: set[MessageType] | None = None
        if msg_type is not None:
            types = set()
            for item in (msg_type if isinstance(msg_type, (list, tuple, set)) else [msg_type]):
                types |= ITCHAT_TYPES.get(item, {item} if isinstance(item, MessageType) else set())
        if not (is_friend_chat or is_group_chat or is_mp_chat):
            is_friend_chat = True

        def decorate(fn):
            self._registered.insert(0, (types, is_friend_chat, is_group_chat, is_mp_chat, fn))
            return fn
        return decorate

    async def _emit(self, event: str, *args):
        for handler in list(self._handlers[event]):
            try:
                result = handler(*args)
                if inspect.isawaitable(result):
                    await result
            except Exception as error:   # a handler bug never stops the bot
                log.exception("wxkit %s 事件处理出错", event)
                if event != "error":
                    await self._emit("error", error)

    async def _dispatch(self, message: Message):
        await self._emit("message", message)
        if not self._registered or message.self():
            return
        room = message.room() is not None
        mp = message.talker().type() == ContactType.Official
        for types, friend, group, mp_chat, fn in self._registered:
            if types is not None and message.type() not in types:
                continue
            if not ((group and room) or (mp_chat and mp) or (friend and not room and not mp)):
                continue
            try:
                reply = fn(message)
                if inspect.isawaitable(reply):
                    reply = await reply
                if reply:
                    await message.say(reply)
            except Exception as error:
                log.exception("wxkit msg_register 处理出错")
                await self._emit("error", error)
            break

    # -- identity ----------------------------------------------------------------
    @property
    def owner(self) -> str:
        """The logged-in account; known before ``run()`` too (scripts calling messages()/say())."""
        if self._account:
            return self._account
        cached, at = getattr(self, "_peeked", ("", 0.0))
        if time.monotonic() - at < 5:
            return cached
        try:
            peeked = self.instance.owner_of(self.native.storage) if self.instance.logged_in() else ""
        except (NativeError, OSError):
            peeked = ""
        self._peeked = (peeked, time.monotonic())
        return peeked

    def is_logged_in(self) -> bool:
        return self._logged_in

    logonoff = is_logged_in

    def user_self(self) -> Contact:
        if not self._logged_in:
            raise NativeError("还没有登录")
        return Contact(self, self.owner)

    current_user = property(user_self)

    def display_name(self, account: str) -> str:
        try:
            return self.native.display_name(account)
        except NativeError:
            return account

    async def logout(self):
        raise NotImplementedError("在手机微信“设置 → 登录设备”里退出，或 `wxkit sandbox stop`")

    # -- lifecycle -----------------------------------------------------------------
    async def start(self):
        if self._task and not self._task.done():
            return
        self._stopping = False
        self._task = asyncio.create_task(self._loop(), name=f"wxkit-{self.name}")

    async def stop(self):
        self._stopping = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None
        self.native.close()

    async def wait(self):
        if self._task:
            await self._task

    def run(self):
        """Blocking: start and serve until Ctrl-C (itchat's run())."""
        async def main():
            await self.start()
            try:
                await self.wait()
            finally:
                await self.stop()
        try:
            asyncio.run(main())
        except KeyboardInterrupt:
            pass

    async def _loop(self):
        watcher = LoginWatcher(self.instance)
        while not self._stopping:
            try:
                state, changed = await asyncio.to_thread(watcher.poll)
                self.login_state = state
                if state.status != ScanStatus.Confirmed:
                    if self._logged_in:
                        await self._on_logout()
                    if changed:
                        await self._emit("scan", state.url, state.status, state)
                    await asyncio.sleep(2)
                    continue
                if not self._logged_in or self._account != self.instance.owner_of(self.native.storage):
                    await self._on_login()
                await self._poll()
                await self._emit("heartbeat", {"at": time.time()})
            except asyncio.CancelledError:
                raise
            except (NativeError, OSError, ValueError) as error:
                log.warning("wxkit %s: %s", self.name, error)
                await self._emit("error", error)
                await asyncio.sleep(8)
                continue
            await asyncio.sleep(max(0.5, self.poll_seconds))

    async def _on_login(self):
        async with self._lock:
            await asyncio.to_thread(self.native.ensure_process)
            storage = self.native.storage
            self._account = self.instance.owner_of(storage)
            self.media = MediaStore(storage, self._account, self.state_dir / "media")
            self._verified = await asyncio.to_thread(self.native.verified_accounts)
            await asyncio.to_thread(self._baseline)
        self._logged_in = True
        await self._emit("login", Contact(self, self._account))
        await self._emit("ready")

    async def _on_logout(self):
        user = Contact(self, self._account or "")
        self._logged_in, self.media = False, None
        await self._emit("logout", user)

    # -- receiving ----------------------------------------------------------------------
    def _cursor_path(self) -> Path:
        return self.state_dir / f"cursors-{self._account}.json"

    def _baseline(self):
        try:
            saved = json.loads(self._cursor_path().read_text())
        except (OSError, json.JSONDecodeError):
            saved = {}
        self.cursors = {}
        for row in self.native.session_list(500):
            cursor = saved.get(row.chat)
            if type(cursor) is not int or cursor < 0:
                waiting = row.unread if self.replay_unread and row.unread and row.sender != self.owner else 0
                cursor = max(0, row.local_id - waiting)
            self.cursors[row.chat] = min(cursor, row.local_id)
        self._save_cursors()

    def _save_cursors(self):
        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self._cursor_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(self.cursors))
        tmp.replace(self._cursor_path())

    async def _poll(self):
        if await asyncio.to_thread(self.native.owner_active):
            return       # host client in the owner's hands
        rows = await asyncio.to_thread(self.native.session_list, 300)
        now = time.time()
        for row in rows:
            chat = row.chat
            cursor = self.cursors.get(chat)
            if cursor is None:
                cursor = self.cursors[chat] = max(0, row.local_id - max(1, row.unread))
            if row.local_id <= cursor:
                continue
            fails, retry_at = self._failures.get(chat, (0, 0.0))
            if now < retry_at:
                continue
            async with self._lock:
                try:
                    rows_new = await asyncio.to_thread(self.native.read_new, chat, cursor, 100)
                except NativeError as error:
                    fails += 1
                    log.warning("wxkit 读取 %s 失败（第 %s 次）: %s", chat, fails, error)
                    self._failures[chat] = (fails, now + min(120, 15 * fails))
                    continue
            self._failures.pop(chat, None)
            if not rows_new:
                # The session row can land a moment before the native message model.
                tries = self._empty.get(chat, (0, 0))
                tries = (tries[0] + 1 if tries[1] == row.local_id else 1, row.local_id)
                self._empty[chat] = tries
                if (row.msg_type & 0xFFFF) not in TYPE_KINDS or tries[0] >= 6:
                    self._empty.pop(chat, None)
                    self.cursors[chat] = row.local_id
                    self._save_cursors()
                continue
            self._empty.pop(chat, None)
            for raw in rows_new:
                if self.transcribe_voice and raw.kind == "voice" and not raw.text and raw.sender != self.owner:
                    raw = dataclasses.replace(raw, text=await self.transcribe(chat, raw.local_id))
                self.cursors[chat] = max(self.cursors.get(chat, 0), raw.local_id)
                self._save_cursors()
                await self._dispatch(Message(self, raw))

    async def transcribe(self, chat: str, local_id: int | str) -> str:
        """WeChat's speech-to-text for one voice message ("" when it gives none)."""
        if await asyncio.to_thread(self.native.owner_active):
            return ""
        async with self._lock:
            try:
                return await asyncio.to_thread(self.native.transcribe, chat, int(local_id))
            except NativeError as error:
                log.info("wxkit 语音 %s/%s 转文字失败：%s", chat, local_id, error)
                return ""

    # -- reading on demand ------------------------------------------------------------------
    async def chats(self, limit: int = 100) -> list[dict]:
        rows = await asyncio.to_thread(self.native.session_list, limit)
        return [{"id": r.chat, "name": self.display_name(r.chat), "unread": r.unread,
                 "timestamp": r.timestamp, "summary": r.summary, "room": r.chat.endswith("@chatroom")}
                for r in rows]

    async def messages(self, chat: str, limit: int = 50, after: int | None = None) -> list[Message]:
        """What the client has loaded for one chat (scroll up in WeChat to load more)."""
        async with self._lock:
            if after is None:
                rows = await asyncio.to_thread(self.native.history, chat, limit)
            else:
                rows = await asyncio.to_thread(self.native.read_new, chat, after, limit)
        return [Message(self, row) for row in rows]

    async def find(self, query: str) -> Contact | None:
        """A contact or room by remark, nickname or id (unique match)."""
        try:
            account = (await asyncio.to_thread(self.native.resolve, [query]))[0]
        except NativeError:
            # No exact remark/nickname: accept a unique substring ("何同学" -> "老师好我是何同学").
            matches = await self.find_like(query)
            if len(matches) != 1:
                return None
            account = matches[0]
        return Room(self, account) if account.endswith("@chatroom") else Contact(self, account)

    async def find_like(self, query: str) -> list[str]:
        """Accounts whose remark or nickname contains ``query`` (case-insensitive)."""
        want = query.strip().casefold()
        if not want:
            return []
        contacts = await asyncio.to_thread(self.native.contacts)
        return [account for account, info in contacts.items()
                if any(want in (info.get(k) or "").casefold() for k in ("remark", "nick"))]

    # -- sending ----------------------------------------------------------------------------
    async def say(self, to: str | Contact, something: "str | FileBox", *,
                  mentions: list[str] | tuple[str, ...] = (), quote: int | None = None) -> Message | None:
        """Send text (split into WeChat-sized bubbles) or a picture; returns the last sent row.
        ``mentions`` (groups only: wxids or names) are real @ mentions on the first bubble;
        ``quote`` (a message's local id in this chat) makes the first bubble a reply to it."""
        chat = to.id if isinstance(to, Contact) else to
        if isinstance(something, Contact):
            raise NotImplementedError("名片发送还不支持")
        if await asyncio.to_thread(self.native.owner_active):
            raise DeliveryError("本机微信在前台，发送已暂停", code="foreground")
        async with self._lock:
            if isinstance(something, FileBox):
                return await self._send_image(chat, something)
            last = None
            for index, piece in enumerate(chunk_text(str(something), MAX_TEXT)):
                receipt = await asyncio.to_thread(self.native.send, chat, piece,
                                                  mentions=list(mentions) if index == 0 else [],
                                                  quote=quote if index == 0 else None)
                if not receipt.confirmed:
                    raise DeliveryError("微信没有返回匹配的回执，请核对聊天记录", code="unconfirmed")
                last = Message(self, NativeMessage(chat, receipt.local_id, int(receipt.timestamp * 1000), piece,
                                                   self.owner, chat, is_group=chat.endswith("@chatroom")))
            return last

    async def _send_image(self, chat: str, box: FileBox) -> Message:
        if not box.mimetype.startswith("image/"):
            raise NotImplementedError("目前只支持发送图片文件")
        outbox = self.native.storage.parent.parent / "wxkit-outbox"     # inside the client's sandbox
        outbox.mkdir(parents=True, exist_ok=True)
        data = box.to_bytes()
        staged = outbox / f"{hashlib.md5(data).hexdigest()}{Path(box.name).suffix.lower() or '.jpg'}"
        if not staged.exists():
            staged.write_bytes(data)
        receipt = await asyncio.to_thread(self.native.send_image, chat, staged)
        if not receipt.confirmed:
            raise DeliveryError("微信没有返回图片消息的回执，请核对聊天记录", code="unconfirmed")
        return Message(self, NativeMessage(chat, receipt.local_id, int(receipt.timestamp * 1000), "",
                                           self.owner, chat, kind="image", msg_type=3))

    # -- itchat aliases ----------------------------------------------------------------------
    async def send(self, msg: str, to_user_name: str = "filehelper"):
        if msg.startswith("@img@"):
            return await self.say(to_user_name, FileBox.from_file(msg[5:]))
        return await self.say(to_user_name, msg.removeprefix("@msg@"))

    send_msg = send

    async def send_image(self, file_dir: str, to_user_name: str = "filehelper"):
        return await self.say(to_user_name, FileBox.from_file(file_dir))

    async def search_friends(self, name: str | None = None, user_name: str | None = None,
                             remark_name: str | None = None, nick_name: str | None = None) -> list[Contact]:
        if not any((name, user_name, remark_name, nick_name)):
            return [self.user_self()]
        found = await self.Contact.find_all()
        result = []
        for c in found:
            if name and name not in (c.alias(), c.name(), c.id):
                continue
            if user_name and c.id != user_name:
                continue
            if remark_name and c.alias() != remark_name:
                continue
            if nick_name and c.name() != nick_name:
                continue
            result.append(c)
        return result

    async def get_friends(self) -> list[Contact]:
        return [c for c in await self.Contact.find_all() if c.type() == ContactType.Personal]

    async def get_chatrooms(self) -> list[Room]:
        return await self.Room.find_all()

    async def search_chatrooms(self, name: str | None = None, user_name: str | None = None) -> list[Room]:
        rooms = await self.Room.find_all()
        return [r for r in rooms if (not name or name in r.topic()) and (not user_name or r.id == user_name)]

    async def get_mps(self) -> list[Contact]:
        return [c for c in await self.Contact.find_all() if c.type() == ContactType.Official]


def chunk_text(text: str, limit: int = MAX_TEXT) -> list[str]:
    """Split text into WeChat-sized bubbles, preferring sentence ends."""
    text = text.strip()
    if not text:
        return []
    limit = max(1, limit)
    chunks: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = limit
        for index in range(limit, max(0, limit // 2), -1):
            if rest[index - 1] in "。！？!?；;…\n":
                cut = index
                break
        piece = rest[:cut].strip()
        if piece:
            chunks.append(piece)
        rest = rest[cut:].strip()
    if rest:
        chunks.append(rest)
    return chunks


__all__ = ["Bot", "Contact", "Room", "Message", "MessageType", "ContactType", "FileBox", "Image", "Quote",
           "ScanStatus", "LoginQR", "chunk_text", "TEXT", "PICTURE", "RECORDING", "ATTACHMENT", "VIDEO",
           "MAP", "CARD", "NOTE", "SHARING"]
Any  # noqa: B018  (typing import kept for annotations in user code)
