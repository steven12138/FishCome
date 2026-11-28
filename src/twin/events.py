"""Event types flowing through the hub.

Every channel normalizes its native updates into `Message`; the hub, session
actors and store all speak this one type.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Message:
    channel: str            # "telegram", "wechat", "console", ...
    chat_id: str            # stable per conversation within a channel
    msg_id: str
    sender_id: str
    sender_name: str
    text: str
    ts: float = field(default_factory=time.time)
    outgoing: bool = False  # sent from the owner's account (by the human or by us)
    by_agent: bool = False  # outgoing AND produced by this agent
    is_group: bool = False
    mentions_me: bool = False
    reply_to_me: bool = False
    kind: str = "text"      # text | image | sticker | voice | video | record | file | link | pat | app | system
    chat_title: str = ""
    quote: str = ""         # "name: quoted text" when this message replies to (quotes) another
    media: str = ""         # local viewable file (image/sticker/video frames); text holds what it shows

    @property
    def key(self) -> tuple[str, str]:
        return (self.channel, self.chat_id)

    def render(self, limit: int = 300) -> str:
        """The message as a person reads it in the chat: text, or "[图片：what it shows]" etc."""
        return render(self.kind, self.text, limit)


MEDIA_LABELS = {"image": "图片", "sticker": "表情", "video": "视频"}
PREFIX_LABELS = {"voice": "语音", "pat": "拍一拍", "system": "系统", "call": "通话", "notification": "通知"}


def render(kind: str, text: str, limit: int = 300) -> str:
    text = (text or "").strip()
    if kind == "text":
        body = text
    elif kind in MEDIA_LABELS:
        body = f"[{MEDIA_LABELS[kind]}：{text}]" if text else f"[{MEDIA_LABELS[kind]}]"
    elif kind in PREFIX_LABELS:
        body = text if text.startswith("[") else f"[{PREFIX_LABELS[kind]}] {text}".strip()
    else:   # record, file, link, transfer, location... already carry their own [label]
        body = text or f"[{kind}]"
    if kind == "record":
        limit = max(limit, 2400)
    return body if len(body) <= limit else body[:limit] + "…"
