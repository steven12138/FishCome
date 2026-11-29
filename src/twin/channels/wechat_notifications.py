"""Read WeChat banners from DankMaterialShell's user-visible notification history."""

import asyncio
import hashlib
import json
import math
import re
import time
from collections import defaultdict
from pathlib import Path

from ..events import Message
from wxkit.instance import Instance


def wechat_focused() -> bool:
    """The owner's own (host) WeChat window has focus."""
    return Instance.host().focused()


class WeChatNotifications:
    name = "wechat"
    preview_only = True
    attention = True

    def __init__(self, cfg, store, path=None):
        self.cfg, self.store = cfg.wechat, store
        self.path = path or Path.home() / ".cache/DankMaterialShell/notification_history.json"
        self.allowed = set()
        self.titles = {}
        self.by_title = {}
        with store.db:
            store.db.execute("CREATE TABLE IF NOT EXISTS notice_source (path TEXT PRIMARY KEY, since REAL)")
            store.db.execute("INSERT OR IGNORE INTO notice_source VALUES (?,?)", (str(self.path), time.time()))
        self.started = store.db.execute(
            "SELECT since FROM notice_source WHERE path=?", (str(self.path),)).fetchone()[0]
        self.focused = False
        self.last_poll = 0.0
        self.last_error = ""
        self.unresolved = []
        self._signature = None
        self._version = None

    def refresh_contacts(self):
        version = (self.store.version(), self.cfg.scope, tuple(self.cfg.reply_chats), tuple(self.cfg.blocklist))
        if version == self._version:
            return
        rows = self.store.db.execute(
            "SELECT DISTINCT chat, json_extract(payload,'$.chat_title') FROM messages "
            "WHERE channel='wechat' AND json_extract(payload,'$.chat_title') != ''")
        by_title, titles, allowed = defaultdict(set), {}, set()
        for chat, title in rows:
            if not chat.startswith("unmatched:"):
                by_title[title].add(chat)
            titles[chat] = title
        blocked = set(self.cfg.blocklist)
        listed = set(self.cfg.reply_chats)
        for chat, title in titles.items():
            if chat == "filehelper" or title in blocked or blocked.intersection(by_title.get(title, ())):
                continue
            if chat in blocked or any(chat in by_title.get(t, ()) for t in blocked):
                continue
            if (chat in listed or any(chat in by_title.get(t, ()) for t in listed)
                    or self.cfg.scope == "all"
                    or self.cfg.scope == "private" and not chat.endswith("@chatroom")):
                allowed.add(chat)
        self.by_title, self.titles, self.allowed = by_title, titles, allowed
        self._version = version

    def allows(self, chat_id):
        return chat_id in self.allowed

    def decode(self, row):
        if not isinstance(row, dict) or row.get("desktopEntry") not in ("wechat", "weixin"):
            return None
        title, body, ident = row.get("summary"), row.get("body"), row.get("id")
        stamp = row.get("timestamp")
        if not all(isinstance(x, str) and x.strip() for x in (title, body, ident)):
            return None
        if (type(stamp) not in (int, float) or not math.isfinite(stamp)
                or not self.started * 1000 <= stamp < 253402300799000):
            return None
        matches = self.by_title.get(title, ())
        if len(matches) != 1:
            if (self.cfg.scope == "list" or title in self.cfg.blocklist
                    or set(matches).intersection(self.cfg.blocklist)):
                return None
            self.unresolved.append({"title": title, "ts": stamp / 1000})
            # A banner does not carry a stable WeChat ID. Keep this one banner
            # isolated, even from other banners with the same display name.
            chat = "unmatched:" + hashlib.sha256(ident.encode()).hexdigest()
            self.allowed.add(chat)
            self.titles[chat] = title
            return Message(self.name, chat, "notice:" + ident, chat, title, body,
                           ts=stamp / 1000, chat_title=title, kind="notification")
        chat = next(iter(matches))
        if not self.allows(chat):
            return None
        group = chat.endswith("@chatroom")
        sender = title
        if group and (m := re.match(r"^([^:：\n]{1,60})[:：]\s*(.+)$", body, re.S)):
            sender, body = m.groups()
        return Message(self.name, chat, "notice:" + ident, sender if group else chat, sender,
                       body, ts=stamp / 1000, is_group=group, chat_title=title,
                       mentions_me=group and ("[有人@我]" in body or "[有人@我]" in title))

    async def poll(self, hub):
        self.focused = await asyncio.to_thread(wechat_focused)
        if self.focused:
            hub.mind.owner_present(60 * self.cfg.focus_hold_minutes)
        stat = self.path.stat()
        signature = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        self.refresh_contacts()
        if signature != self._signature:
            rows = json.loads(await asyncio.to_thread(self.path.read_text, encoding="utf-8"))["notifications"]
            if not isinstance(rows, list):
                raise ValueError("notifications must be a list")
            self.unresolved = []
            messages = (self.decode(r) for r in rows)
            for m in sorted((m for m in messages if m), key=lambda m: m.ts):
                hub.receive(m)
            self._signature = signature
        self.last_poll, self.last_error = time.time(), ""

    async def run(self, hub):
        self.refresh_contacts()
        for m, due in self.store.attention_messages(include_holds=True, include_running=True):
            if m.channel == self.name and self.allows(m.chat_id):
                hub.mind.offer(m, abs(due))
        while True:
            try:
                await self.poll(hub)
            except (OSError, ValueError, KeyError) as exc:
                self.last_error = str(exc)
            await asyncio.sleep(max(.5, self.cfg.poll_seconds))

    async def send(self, target, text, by_agent=True):
        raise ValueError("桌面通知通道只生成预览，请在微信里发送")

    def status(self):
        return {"source": "desktop_notifications", "ready": bool(self.last_poll and not self.last_error),
                "focused": self.focused, "preview_only": True, "last_poll": self.last_poll, "error": self.last_error,
                "unresolved_titles": self.unresolved[-30:], "poll_seconds": self.cfg.poll_seconds,
                "chats": [{"chat": c, "title": self.titles[c]} for c in sorted(self.allowed)]}
