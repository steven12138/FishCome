"""Telethon user-session adapter. Login is a separate, interactive operation."""

import asyncio
from collections import defaultdict

from telethon import TelegramClient, events, types, utils

from ..config import Config, load_env
from ..events import Message
from .base import Inbox


def _app_keys(cfg: Config) -> tuple[str | None, str | None]:
    """The Telegram app id/hash: this profile's .env, else the project's (a profile such as
    profiles/sandbox-agent has none of its own). Only the app keys are shared; the login
    session stays in each profile's data directory."""
    api_id, api_hash = cfg.secret("TELEGRAM_API_ID"), cfg.secret("TELEGRAM_API_HASH")
    for folder in [cfg.root, *cfg.root.parents]:
        if api_id and api_hash:
            break
        env = load_env(folder / ".env")
        api_id, api_hash = api_id or env.get("TELEGRAM_API_ID"), api_hash or env.get("TELEGRAM_API_HASH")
        if (folder / "pyproject.toml").exists():
            break
    return api_id, api_hash


def client_for(cfg: Config) -> TelegramClient:
    api_id, api_hash = _app_keys(cfg)
    if not api_id or not api_hash:
        raise ValueError("Set id= and hash= in .env first")
    session = cfg.root / cfg.telegram.session
    session.parent.mkdir(parents=True, exist_ok=True)
    return TelegramClient(str(session), int(api_id), api_hash, sequential_updates=True)


def normalize(msg, *, group: bool, reply_to_me: bool = False, by_agent: bool = False) -> Message:
    return Message("telegram", str(msg.chat_id), str(msg.id), str(msg.sender_id),
                   utils.get_display_name(msg.sender) or str(msg.sender_id), msg.raw_text or "",
                   ts=msg.date.timestamp(), outgoing=bool(msg.out), by_agent=by_agent, is_group=group,
                   mentions_me=bool(msg.mentioned), reply_to_me=reply_to_me,
                   kind="forward" if msg.fwd_from else ("text" if msg.raw_text else "media"))


class Telegram:
    name = "telegram"

    def __init__(self, client: TelegramClient, peers: list[str]):
        self.client, self.peers = client, peers
        self.allowed: set[str] = set()
        self.locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.owner_id = 0
        self.ready = False
        self.titles: dict[str, str] = {}

    def allows(self, chat_id: str) -> bool:
        return chat_id in self.allowed

    async def resolve(self):
        for peer in self.peers:
            value = str(peer)
            entity = await self.client.get_input_entity(int(value) if value.lstrip("-").isdigit() else value)
            chat = str(utils.get_peer_id(entity))
            self.allowed.add(chat)
            try:
                self.titles[chat] = utils.get_display_name(await self.client.get_entity(entity)) or value
            except Exception:  # titles are cosmetic
                self.titles[chat] = value

    async def on_message(self, event, inbox: Inbox):
        if not (event.is_private or event.is_group):
            return
        msg = event.message
        reply = None
        if event.is_group and msg.is_reply and not msg.out and self.allows(str(msg.chat_id)):
            reply = await msg.get_reply_message()
        message = normalize(msg, group=event.is_group, reply_to_me=bool(reply and reply.sender_id == self.owner_id))
        if message.outgoing and self.allows(message.chat_id):
            # Hold account echoes until the sender has recorded the exact Telegram receipt.
            async with self.locks[message.chat_id]:
                inbox.receive(message)
        else:
            inbox.receive(message)

    def on_typing(self, update, inbox: Inbox):
        if not isinstance(getattr(update, "action", None), types.SendMessageTypingAction):
            return
        if isinstance(update, (types.UpdateChatUserTyping, types.UpdateChannelUserTyping)):
            if utils.get_peer_id(update.from_id) == self.owner_id:
                peer = (types.PeerChat(update.chat_id) if isinstance(update, types.UpdateChatUserTyping)
                        else types.PeerChannel(update.channel_id))
                inbox.owner_typing((self.name, str(utils.get_peer_id(peer))))

    async def run(self, inbox: Inbox):
        await self.client.connect()
        try:
            if not await self.client.is_user_authorized():
                raise ValueError("Telegram requires interactive login: uv run twin telegram-login")
            self.owner_id = (await self.client.get_me()).id
            await self.resolve()
            self.ready = True
            async def message(event):
                await self.on_message(event, inbox)

            async def typing(event):
                self.on_typing(event, inbox)

            self.client.add_event_handler(message, events.NewMessage())
            self.client.add_event_handler(typing, events.Raw())
            try:
                await self.client.run_until_disconnected()
            finally:
                self.client.remove_event_handler(message)
                self.client.remove_event_handler(typing)
        finally:
            await self.client.disconnect()

    def status(self) -> dict:
        return {"ready": self.ready, "chats": [{"chat": c, "title": self.titles.get(c, c)}
                                               for c in sorted(self.allowed)],
                "configured": [str(p) for p in self.peers]}

    async def send(self, target: Message, text: str, by_agent: bool = True) -> Message:
        if not self.allows(target.chat_id):
            raise ValueError("Telegram chat outside reply_chats")
        reply_to = int(target.msg_id) if by_agent and target.is_group and target.msg_id.isdigit() else None
        async with self.locks[target.chat_id]:
            sent = await self.client.send_message(int(target.chat_id), text, parse_mode=None, reply_to=reply_to)
            return normalize(sent, group=target.is_group, by_agent=by_agent)
