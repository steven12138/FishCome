"""Import full WeChat history from the local message_N.db files.

Needs the databases' raw keys in the instance's key cache (wxkit.keys); capture
them with `twin wechat-keys --watch` while (re)starting WeChat. Rows keep their
native `local_id` as msg_id, the same id the live channel uses, so importing
twice, or importing what the live channel already stored, adds nothing.
"""

from __future__ import annotations

import re

from wxkit.db import WeChatDB
from wxkit.keys import db_salt
from wxkit.parse import parse_content

from ..events import Message
from .store import Store

GROUP_PREFIX = re.compile(r"^([\w@.\-]+):\n")
SKIP_PREFIXES = ("gh_", "@placeholder", "brandsessionholder", "notifymessage", "weixin", "fmessage")


def missing_keys(db: WeChatDB) -> list[str]:
    return [p.name for p in db.message_dbs() if db_salt(p) not in db.keys]


def sessions(db: WeChatDB) -> list[str]:
    rows = db.query(db.storage / "session/session.db", "SELECT username FROM SessionTable")
    return [r["username"] for r in rows
            if r["username"] and not r["username"].startswith(SKIP_PREFIXES) and r["username"] != "filehelper"]


def to_message(row: dict, chat: str, owner: str, owner_name: str, title: str,
               names: dict[str, dict]) -> Message | None:
    group = chat.endswith("@chatroom")
    text, sender = row["text"], row["sender"]
    if group and not row["outgoing"] and (m := GROUP_PREFIX.match(text)):
        sender = sender or m.group(1)
        text = text[m.end():]
    kind = row["kind"]
    quote = quote_sender = ""
    if kind in {"text", "app"}:
        parsed = parse_content(text, chat)
        text, kind = parsed["text"], parsed["kind"]
        quote, quote_sender = parsed.get("quote", ""), parsed.get("quote_sender", "")
    elif kind != "system":
        text = ""
    if kind == "text" and not text.strip():
        return None
    outgoing = row["outgoing"] or sender == owner
    contact = names.get(sender, {})
    name = owner_name if outgoing else (contact.get("remark") or contact.get("nick") or (title if not group else sender))
    return Message("wechat", chat, str(row["local_id"]), sender or (owner if outgoing else chat), name, text,
                   ts=row["ts"], outgoing=outgoing, is_group=group, kind=kind, chat_title=title,
                   quote=quote, reply_to_me=bool(quote_sender) and quote_sender == owner)


def import_history(store: Store, db: WeChatDB, owner_name: str, chats: list[str] | None = None,
                   per_chat: int = 2000, progress=print) -> dict[str, int]:
    if missing := missing_keys(db):
        raise RuntimeError(f"缺少密钥：{', '.join(missing)}。先运行 `twin wechat-keys --watch`，然后重启微信。")
    names = db.contacts()
    wanted = sessions(db)
    if chats:
        by_name = {}
        for username, c in names.items():
            for value in (c.get("remark"), c.get("nick"), username):
                if value:
                    by_name.setdefault(value, username)
        wanted = [by_name.get(c, c) for c in chats]
    owner = db.self_id
    counts: dict[str, int] = {}
    for chat in wanted:
        contact = names.get(chat, {})
        title = contact.get("remark") or contact.get("nick") or chat
        added = 0
        for row in db.history(chat, owner, per_chat):
            message = to_message(row, chat, owner, owner_name, title, names)
            if message is not None and store.add(message):
                added += 1
        if added:
            counts[chat] = added
            progress(f"{title}: {added} 条")
    return counts
