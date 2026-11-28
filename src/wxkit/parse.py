"""Native message rows -> what a person sees (text, quotes, forwarded history, app cards)."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"}
OBJECT_CHAR = "\ufffc"      # what a staged picture reads as in the input field's plain text


@dataclass(frozen=True)
class SessionInfo:
    timestamp: int
    local_id: int
    msg_type: int


@dataclass(frozen=True)
class SessionRow:
    """One line of the chat list, as a person sees it at a glance."""
    chat: str
    unread: int
    timestamp: int
    local_id: int
    msg_type: int
    sender: str
    summary: str


@dataclass
class NativeMessage:
    chat: str
    local_id: int
    timestamp_ms: int
    text: str
    sender: str
    recipient: str
    is_group: bool = False
    mentions_me: bool = False
    sender_name: str = ""     # the sender's nickname in this chat (group nickname)
    kind: str = "text"
    quote_sender: str = ""    # account of the person whose message this one quotes
    quote: str = ""           # "name: text" of the quoted message
    reply_to_me: bool = False
    msg_type: int = 1          # native local type (1 text, 3 image, 34 voice, 47 sticker, 49 app…)
    media_md5: str = ""        # image/video/sticker file md5
    sticker: str = ""          # the sticker's <emoji> XML (CDN url, aeskey, caption)
    media: str = ""            # local viewable file, filled in by the channel
    uuid: str = ""             # msgsource uuid of a media row (quotes of it carry the same uuid)
    quote_uuid: str = ""       # uuid of the quoted media message
    quote_md5: str = ""        # md5 of a quoted sticker
    svrid: int = 0             # server message id (+0x1B0); quotes name it in <refermsg><svrid>
    quote_svrid: int = 0       # server id of the quoted message



APPMSG_KINDS = {"3": "music", "4": "link", "5": "link", "6": "file", "8": "sticker", "19": "record",
                "33": "app", "36": "app", "51": "channels", "53": "app", "62": "pat", "74": "file",
                "2000": "transfer", "2001": "redpacket"}
REFER_KINDS = {"3": "[图片]", "34": "[语音]", "43": "[视频]", "47": "[表情]", "48": "[位置]"}
RECORD_ITEM = {"2": "[图片]", "3": "[语音]", "4": "[视频]", "8": "[文件]", "15": "[视频]", "47": "[表情]",
               "29": "[音乐]", "6": "[位置]"}
# Native local message types (low 16 bits of the row's type field).
TYPE_KINDS = {1: "text", 3: "image", 34: "voice", 42: "card", 43: "video", 47: "sticker", 48: "location",
              49: "app", 50: "call", 10000: "system", 10002: "system"}
_ACCOUNT_PREFIX = re.compile(r"^([\w@.\-]+):\n(?=\s*<)")
_MD5 = re.compile(r"[0-9a-f]{32}")


def _tag(body: str, name: str) -> str:
    match = re.search(f"<{name}(?:\\s[^>]*)?>(.*?)</{name}>", body, re.S)
    if not match:
        return ""
    value = match.group(1).strip()
    if value.startswith("<![CDATA[") and value.endswith("]]>"):
        value = value[9:-3]
    return html.unescape(value).strip()


def _xml_attr(body: str, name: str) -> str:
    match = re.search(rf'\b{name}\s*=\s*"([^"]*)"', body)
    return html.unescape(match.group(1)).strip() if match else ""


def parse_record(appmsg: str, limit: int = 2400) -> str:
    """A forwarded chat history (appmsg 19) as "title" plus one "name: text" line per item."""
    title = _tag(appmsg.split("<recorditem>", 1)[0], "title")
    inner = _tag(appmsg, "recorditem")
    items = re.findall(r"<dataitem\b([^>]*)>(.*?)</dataitem>", inner, re.S) if inner else []
    lines = []
    for attrs, body in items:
        kind = _xml_attr(attrs, "datatype")
        name = _tag(body, "sourcename")
        text = _tag(body, "datadesc")
        if kind == "17":
            text = f"[聊天记录] {_tag(body, 'datatitle') or text}"
        elif kind in ("5", "8", "33", "36"):
            text = f"[{'链接' if kind == '5' else '文件' if kind == '8' else '小程序'}] {_tag(body, 'datatitle') or text}"
        elif kind in RECORD_ITEM and not text:
            text = RECORD_ITEM[kind]
        elif kind in ("2", "4", "47") and text in ("", "[图片]"):
            text = RECORD_ITEM.get(kind, text)
        if not text:
            continue
        line = f"{name}: {text}" if name else text
        lines.append(" ".join(line.split()))
    if not lines:
        lines = [line for line in _tag(appmsg.split("<recorditem>", 1)[0], "des").splitlines() if line.strip()]
    body, used = [], len(title) + 10
    for line in lines:
        if used + len(line) > limit:
            body.append(f"…（共 {len(lines)} 条，后面省略）")
            break
        body.append(line[:300])
        used += len(line) + 1
    return "\n".join([f"[聊天记录] {title}".strip(), *body])


def parse_content(raw: str, chat: str = "") -> dict:
    """Turn a native row's text into what a person sees.

    Plain text passes through. Rich messages arrive as `account:\n<?xml…<msg>`;
    a quote reply (appmsg type 57) becomes its reply text plus the quoted
    person and content; a forwarded chat history (19) becomes its lines; other
    app messages (links, files, mini programs, transfers) keep a readable
    title/description and a non-text kind.
    """
    text = _ACCOUNT_PREFIX.sub("", raw, count=1)
    stripped = text.lstrip()
    if not (stripped.startswith("<?xml") or stripped.startswith("<msg") or stripped.startswith("<sysmsg")):
        return {"text": raw, "kind": "text"}
    if "<sysmsg" in stripped[:200]:
        content = _tag(stripped, "content") or _tag(stripped, "plain") or _tag(stripped, "text")
        return {"text": re.sub(r"<[^>]+>", "", content)[:300], "kind": "system"}
    appmsg = stripped[stripped.find("<appmsg"):] if "<appmsg" in stripped else ""
    if not appmsg:
        if "<emoji" in stripped:
            return {"text": "", "kind": "sticker", "sticker": stripped}
        if "<location" in stripped:
            place = _xml_attr(stripped, "poiname") or _xml_attr(stripped, "label")
            return {"text": f"[位置] {place}".strip(), "kind": "location"}
        if re.search(r"<msg\s[^>]*\bnickname=", stripped):
            return {"text": f"[名片] {_xml_attr(stripped, 'nickname')}", "kind": "card"}
        kind = ("image" if "<img" in stripped else "video" if "<videomsg" in stripped
                else "voice" if "<voicemsg" in stripped else "app")
        return {"text": "", "kind": kind}
    head = appmsg.split("<refermsg>", 1)[0].split("<recorditem>", 1)[0]
    title, kind_id = _tag(head, "title"), _tag(head, "type")
    if kind_id == "57":
        refer = appmsg[appmsg.find("<refermsg>"):] if "<refermsg>" in appmsg else ""
        fromusr, chatusr = _tag(refer, "fromusr"), _tag(refer, "chatusr")
        quoted_by = chatusr or (fromusr if fromusr != chat else "")
        name = _tag(refer, "displayname")
        refer_type = _tag(refer, "type")
        content = _tag(refer, "content")
        media_ref = {}
        if (svrid := _tag(refer, "svrid")).isdigit():
            media_ref["quote_svrid"] = int(svrid)
        if refer_type in REFER_KINDS:
            source = _tag(refer, "msgsource")
            if uuid := _tag(source, "uuid").rstrip("_"):
                media_ref["quote_uuid"] = uuid
            if refer_type == "47" and (md5 := _xml_attr(content, "md5").lower()) and _MD5.fullmatch(md5):
                media_ref["quote_md5"] = md5
            content = REFER_KINDS[refer_type]
        elif content.lstrip().startswith(("<?xml", "<msg")):
            inner = _ACCOUNT_PREFIX.sub("", content, count=1)
            content = (parse_record(inner, 200).replace("\n", " ") if "<recorditem>" in inner
                       else _tag(inner, "title") or "[消息]")
        content = _ACCOUNT_PREFIX.sub("", content, count=1)
        return {"text": title, "kind": "text", "quote_sender": quoted_by,
                "quote": f"{name}: {content}"[:300] if (name or content) else "", **media_ref}
    kind = APPMSG_KINDS.get(kind_id, "app")
    des = _tag(head, "des")
    if kind == "record":
        return {"text": parse_record(appmsg), "kind": "record"}
    if kind == "pat":
        return {"text": title, "kind": "pat"}
    if kind == "sticker":
        return {"text": "", "kind": "sticker", "md5": _tag(appmsg, "emoticonmd5").lower()}
    if kind == "channels":
        feed = appmsg[appmsg.find("<finderFeed>"):] if "<finderFeed>" in appmsg else ""
        author, desc = _tag(feed, "nickname"), _tag(feed, "desc")
        return {"text": f"[视频号] {author}: {desc or title}".strip()[:300], "kind": "link"}
    if kind == "transfer":
        return {"text": f"[转账] {des or title}".strip(), "kind": "transfer"}
    if kind == "redpacket":
        return {"text": f"[红包] {title}".strip(), "kind": "redpacket"}
    if kind == "file":
        return {"text": f"[文件] {title}", "kind": "file"}
    if kind == "app" and kind_id in ("33", "36"):
        source = _tag(appmsg, "sourcedisplayname")
        return {"text": f"[小程序{' ' + source if source else ''}] {title}", "kind": "app"}
    label = {"link": "[链接]", "music": "[音乐]"}.get(kind, "")
    body = title if not des or des == title else f"{title} — {des[:120]}"
    return {"text": f"{label} {body}".strip() if label else body, "kind": kind}


