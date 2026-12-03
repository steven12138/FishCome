"""Telegram news channels the owner follows, read-only: something to read in free time.

The owner's Telegram session (`twin telegram-login`, same session file as the Telegram channel)
polls the channels listed in `[telegram] news_channels` every few minutes and keeps their new posts
in `news_posts`. Nothing is ever sent to Telegram. A channel can be given as @username, t.me link,
numeric id, or its display name as it appears in the owner's chat list (e.g. "风向旗").

The main loop sees unread headlines in its free moments (`FocusLoop.leisure`) and opens a post with
the `read_news` tool; what it read becomes a finding it can share with someone later. Sharing a post
is done the way the owner does it: the post's own text pasted whole, its picture after it, and a
word or two of one's own (reply's `news_id`) — no link, no summary.
"""

from __future__ import annotations

import asyncio
import logging
import time

log = logging.getLogger(__name__)

POLL_SECONDS = 10 * 60
KEEP_SECONDS = 4 * 86400
FIRST_FETCH = 15          # posts per channel on first sight
SCHEMA = """CREATE TABLE IF NOT EXISTS news_posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT, post INTEGER, ts REAL, title TEXT,
    text TEXT, link TEXT, read REAL DEFAULT 0, UNIQUE(channel, post))"""
# raw: the post exactly as the channel wrote it (what gets pasted when forwarding; `text` carries
# the addresses behind hyperlinked words for reading). media: its picture, downloaded, if any.


def ensure_schema(store):
    store.db.execute(SCHEMA)
    columns = {row[1] for row in store.db.execute("PRAGMA table_info(news_posts)")}
    for name in ("raw", "media"):
        if name not in columns:
            store.db.execute(f"ALTER TABLE news_posts ADD COLUMN {name} TEXT DEFAULT ''")


def configured(cfg) -> bool:
    return bool(getattr(cfg.telegram, "news_channels", None))


def connected(hub) -> bool:
    """Channels are configured *and* the logged-in Telegram account found at least one of them:
    only then is there anything for read_news to read."""
    reader = getattr(hub, "news", None)
    return bool(reader is not None and reader.ready and configured(reader.cfg))


def unread(store, limit: int = 8, since: float = 0.0) -> list[dict]:
    ensure_schema(store)
    rows = store.db.execute(
        "SELECT id, title, ts, text FROM news_posts WHERE read = 0 AND ts > ? ORDER BY ts DESC LIMIT ?",
        (since or time.time() - 2 * 86400, limit)).fetchall()
    return [{"id": i, "channel": t, "time": time.strftime("%m-%d %H:%M", time.localtime(ts)),
             "head": " ".join((x or "").split())[:90]} for i, t, ts, x in rows]


def unread_count(store) -> int:
    ensure_schema(store)
    return store.db.execute("SELECT count(*) FROM news_posts WHERE read = 0 AND ts > ?",
                            (time.time() - 2 * 86400,)).fetchone()[0]


def post(store, post_id: int) -> dict | None:
    """One post as stored, without marking it read."""
    ensure_schema(store)
    row = store.db.execute("SELECT id, title, ts, text, link, raw, media FROM news_posts WHERE id = ?",
                           (int(post_id),)).fetchone()
    if not row:
        return None
    from pathlib import Path
    media = row[6] if row[6] and Path(row[6]).is_file() else ""
    return {"id": row[0], "channel": row[1], "time": time.strftime("%m-%d %H:%M", time.localtime(row[2])),
            "text": row[3], "link": row[4], "raw": row[5] or (row[3] or "").split("\n\n链接：\n")[0], "media": media}


def open_post(store, post_id: int) -> dict | None:
    found = post(store, post_id)
    if found:
        with store.db:
            store.db.execute("UPDATE news_posts SET read = ? WHERE id = ?", (time.time(), post_id))
    return found


def _sources(msg) -> list[tuple[str, str]]:
    """The addresses behind hyperlinked words in a post, minus Telegram's own (the channel's
    "投稿 / 茶馆" footer, links to other channels)."""
    from telethon.tl.types import MessageEntityTextUrl
    out, seen = [], set()
    try:
        pairs = msg.get_entities_text(MessageEntityTextUrl)
    except Exception:
        return []
    for entity, label in pairs:
        url = (entity.url or "").strip()
        if not url.startswith(("http://", "https://")) or url in seen:
            continue
        if url.split("//", 1)[1].startswith(("t.me/", "telegram.me/", "telegram.org/")):
            continue
        seen.add(url)
        out.append((" ".join(label.split())[:40] or url, url))
    return out[:6]


class TelegramNews:
    """Polls the configured channels with the owner's Telegram session; stores posts, sends nothing."""

    def __init__(self, cfg, store, client=None):
        self.cfg, self.store = cfg, store
        self.client = client          # the Telegram channel's client when that runs in this process
        self.channels: list[tuple[object, str, str]] = []    # (entity, title, username)
        self.error = ""
        self.ready = False            # logged in and following at least one channel

    async def _resolve(self, client):
        from telethon import utils
        wanted = [str(c).strip() for c in self.cfg.telegram.news_channels if str(c).strip()]
        by_name: dict[str, object] = {}
        found = []
        for want in wanted:
            handle = want.removeprefix("https://").removeprefix("t.me/").removeprefix("@").strip("/")
            entity = None
            if handle.lstrip("-").isdigit() or handle.isascii():
                try:
                    entity = await client.get_entity(int(handle) if handle.lstrip("-").isdigit() else handle)
                except Exception:
                    entity = None
            if entity is None:
                if not by_name:     # display names: look through the owner's own chat list once
                    async for dialog in client.iter_dialogs():
                        if dialog.is_channel and not dialog.is_group:     # broadcast channels, not chat groups
                            by_name.setdefault(dialog.name.strip(), dialog.entity)
                entity = by_name.get(want) or next(
                    (e for name, e in by_name.items() if want in name), None)
            if entity is None:
                log.warning("news: channel %r not found in the Telegram account", want)
                continue
            found.append((entity, utils.get_display_name(entity) or want, getattr(entity, "username", "") or ""))
        self.channels = found
        if wanted and not found:
            self.error = "一个频道都没找到：用 @用户名、t.me 链接，或频道在你 Telegram 列表里显示的名字"
        log.info("news: following %s", ", ".join(t for _, t, _ in found) or "nothing")

    async def _fetch(self, client, entity, title: str, username: str):
        from telethon import utils
        channel = str(utils.get_peer_id(entity))
        last = self.store.db.execute("SELECT max(post) FROM news_posts WHERE channel = ?", (channel,)).fetchone()[0]
        rows = []
        async for msg in client.iter_messages(entity, limit=FIRST_FETCH if not last else 100, min_id=last or 0):
            text = (msg.message or "").strip()
            if not text:
                continue        # photo/video-only posts: nothing to read
            sources = _sources(msg)
            if sources:
                # msg.message is plain text: a hyperlinked word ("githubstatus.com", "BiliBili") loses
                # its address. Keep them, so the post can be shared with its source.
                text = text[:5400] + "\n\n链接：\n" + "\n".join(f"- {label}：{url}" for label, url in sources)
            # A private channel's post has no public address; its source is the next best link.
            link = f"https://t.me/{username}/{msg.id}" if username else (sources[0][1] if sources else "")
            media = ""
            if getattr(msg, "photo", None):
                # Its picture, so forwarding it looks like the owner's: text, then the image.
                path = self.cfg.data_dir / "media" / f"tg_{channel.lstrip('-')}_{msg.id}.jpg"
                try:
                    media = str(await client.download_media(msg, file=str(path)) or "")
                except Exception as error:
                    log.info("news: picture of %s/%s not saved (%s)", title, msg.id, type(error).__name__)
            rows.append((channel, msg.id, msg.date.timestamp(), title, text[:6000], link,
                         (msg.message or "").strip()[:6000], media))
        if rows:
            with self.store.db:
                self.store.db.executemany(
                    "INSERT OR IGNORE INTO news_posts (channel, post, ts, title, text, link, raw, media) "
                    "VALUES (?,?,?,?,?,?,?,?)", rows)

    async def run(self):
        ensure_schema(self.store)
        own = self.client is None
        if own:
            from .channels.telegram import client_for
            try:
                client = client_for(self.cfg)
            except ValueError as error:
                self.error = str(error)
                log.warning("news: %s", error)
                return
            await client.connect()
        else:
            client = self.client
            await client.connect()       # no-op when the channel already connected the shared client
        try:
            if not await client.is_user_authorized():
                self.error = "Telegram 还没登录：在控制台「Telegram」页登录"
                log.warning("news: %s", self.error)
                return
            await self._resolve(client)
            self.ready = bool(self.channels)
            while True:
                for entity, title, username in self.channels:
                    try:
                        await self._fetch(client, entity, title, username)
                    except Exception as error:
                        log.info("news: fetching %s failed (%s)", title, type(error).__name__)
                old = time.time() - KEEP_SECONDS
                from pathlib import Path
                for (media,) in self.store.db.execute(
                        "SELECT media FROM news_posts WHERE ts < ? AND media != ''", (old,)).fetchall():
                    Path(media).unlink(missing_ok=True)
                with self.store.db:
                    self.store.db.execute("DELETE FROM news_posts WHERE ts < ?", (old,))
                await asyncio.sleep(POLL_SECONDS)
        finally:
            self.ready = False
            if own:
                await client.disconnect()
