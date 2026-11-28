"""Twin message events <-> MaiBot adapter message dicts. Pure functions, no I/O."""

from typing import Any, Dict, List, Optional, Tuple

import base64
import hashlib

MEDIA_SEGMENT = {"image": "image", "sticker": "emoji"}


def message_id(payload: Dict[str, Any]) -> str:
    return f"{payload['chat_id']}#{payload['msg_id']}"


def twin_msg_id(maibot_id: str) -> str:
    """The Twin msg_id inside one of our MaiBot message ids ("chat#id"); foreign ids pass through."""
    return maibot_id.rsplit("#", 1)[-1] if "#" in maibot_id else maibot_id


def inbound(payload: Dict[str, Any], account_id: str, platform: str,
            media: Optional[bytes] = None) -> Dict[str, Any]:
    """One stored Twin message as MaiBot's inbound adapter message.

    Pictures and stickers keep their bytes (MaiBot shows and stores them) but carry
    Twin's description as the component text, so MaiBot does not describe them again.
    """
    segments: List[Dict[str, Any]] = []
    quote = str(payload.get("quote") or "")
    if quote:
        name, _, content = quote.partition(": ")
        label = f"（回复 {name}：{content}）" if content else f"（回复：{quote}）"
        segments.append({"type": "text", "data": label + " "})
    kind = payload.get("kind") or "text"
    rendered = str(payload.get("rendered") or payload.get("text") or "")
    if kind == "text":
        if payload.get("text"):
            segments.append({"type": "text", "data": str(payload["text"])})
    elif kind in MEDIA_SEGMENT and media:
        segments.append({
            "type": MEDIA_SEGMENT[kind],
            "data": rendered,
            "hash": hashlib.sha256(media).hexdigest(),
            "binary_data_base64": base64.b64encode(media).decode("ascii"),
        })
    elif rendered:
        segments.append({"type": "text", "data": rendered})
    if not segments:
        segments.append({"type": "text", "data": f"[{kind}]"})
    sender = account_id if payload.get("outgoing") else str(payload.get("sender_id") or "")
    nickname = str(payload.get("sender_name") or sender)
    info: Dict[str, Any] = {
        "user_info": {"user_id": sender, "user_nickname": nickname},
        "additional_config": {"twin_msg_id": payload["msg_id"], "twin_kind": kind,
                              "twin_by_agent": bool(payload.get("by_agent"))},
    }
    if payload.get("is_group"):
        info["group_info"] = {"group_id": str(payload["chat_id"]),
                              "group_name": str(payload.get("chat_title") or payload["chat_id"])}
    mentioned = bool(payload.get("mentions_me") or payload.get("reply_to_me"))
    return {
        "platform": platform,
        "account_id": account_id,
        "scope": None,
        "message_id": message_id(payload),
        "timestamp": str(payload.get("ts") or ""),
        "message_info": info,
        "raw_message": segments,
        "is_at": mentioned,
        "is_mentioned": mentioned,
        "is_picture": kind == "image",
        "is_emoji": kind == "sticker",
    }


def outbound_target(message: Dict[str, Any]) -> Tuple[str, bool]:
    info = message["message_info"]
    group = info.get("group_info") or {}
    extra = info.get("additional_config") or {}
    if group.get("group_id"):
        return str(group["group_id"]), True
    if extra.get("platform_io_target_group_id"):
        return str(extra["platform_io_target_group_id"]), True
    if extra.get("platform_io_target_user_id"):
        return str(extra["platform_io_target_user_id"]), False
    raise ValueError("出站消息缺少目标聊天 ID")


def outbound_parts(message: Dict[str, Any]) -> Tuple[str, List[bytes], str]:
    """(text, images, reply_to twin msg id). @ segments become "@name " text like WeChat shows them."""
    text, images, reply_to = "", [], ""
    for segment in message.get("raw_message") or []:
        kind, data = segment.get("type"), segment.get("data")
        if kind == "text":
            if not isinstance(data, str):
                raise ValueError("文本段必须是字符串")
            text += data
        elif kind == "at":
            data = data if isinstance(data, dict) else {"target_user_id": str(data)}
            name = data.get("target_user_cardname") or data.get("target_user_nickname") or data.get("target_user_id")
            text += f"@{name} "
        elif kind == "reply":
            target = data.get("target_message_id") if isinstance(data, dict) else data
            reply_to = twin_msg_id(str(target or ""))
        elif kind in {"image", "emoji"}:
            raw = segment.get("binary_data_base64") or (data if isinstance(data, str) else "")
            if not raw:
                raise ValueError("图片段缺少内容")
            images.append(base64.b64decode(raw, validate=True))
        elif kind == "voice":
            raise ValueError("微信通道暂不支持发语音")
        else:
            raise ValueError(f"暂不支持发送 {kind} 消息")
    return text.strip(), images, reply_to
