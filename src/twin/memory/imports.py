"""History ingestion writes to the store only. Imported records never wake actors."""

import json
import math
from pathlib import Path

from telethon import utils

from ..channels.telegram import client_for, normalize
from ..config import Config
from ..events import Message
from .store import Store


def import_wechat(path: Path, store: Store) -> int:
    inserted = 0
    with path.open(encoding="utf-8") as stream:
        for number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
                if type(item["outgoing"]) is not bool or not isinstance(item["text"], str):
                    raise ValueError("expected boolean outgoing and string text")
                stamp = float(item["ts"])
                if not math.isfinite(stamp):
                    raise ValueError("ts must be a Unix timestamp")
                identifiers = [item[k] for k in ("chat_id", "msg_id", "sender_id")]
                if not all(isinstance(v, (int, str)) and str(v).strip() for v in identifiers):
                    raise ValueError("missing identifiers")
                chat, mid, sender = map(str, identifiers)
                message = Message("wechat", chat, mid, sender, str(item.get("sender_name", sender)),
                                  item["text"], ts=stamp, outgoing=item["outgoing"],
                                  by_agent=item.get("by_agent", False) is True,
                                  is_group=item.get("is_group", False) is True)
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(f"Invalid exported message at line {number}: {exc}") from exc
            inserted += store.add(message)
    return inserted


async def import_telegram(cfg: Config, store: Store, names: list[str]) -> int:
    client = client_for(cfg)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise ValueError("Run uv run twin telegram-login first")
        matches = {name: [] for name in names}
        async for dialog in client.iter_dialogs():
            if not dialog.is_user:
                continue
            entity = dialog.entity
            username = getattr(entity, "username", None)
            aliases = {str(dialog.id), utils.get_display_name(entity).casefold()}
            if username:
                aliases.update((username.casefold(), "@" + username.casefold()))
            for name in matches:
                if name.casefold() in aliases:
                    matches[name].append(entity)
        for name, peers in matches.items():
            if len(peers) != 1:
                raise ValueError(f"{name!r} matched {len(peers)} private chats; use an exact @username or ID")
        inserted = 0
        for peers in matches.values():
            recent = await client.get_messages(peers[0], limit=max(0, cfg.telegram.backfill))
            for msg in reversed(recent):
                if msg.raw_text is not None:
                    inserted += store.add(normalize(msg, group=False))
        return inserted
    finally:
        await client.disconnect()
