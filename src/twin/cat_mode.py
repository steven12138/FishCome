"""A temporary, opt-in way for a WeChat contact to talk to the agent."""

import re

from .events import Message

START = re.compile(
    r"(?:(?:ok|好啊?|哦)[？?，,。\s]+)?(?:/猫娘|(?:猫娘模式|小猫娘模式)[、，,\s]*(?:启动|开启|打开|开一下)|"
    r"(?:(?:那|所以)?(?:你)?(?:现在)?(?:能不能|能|可以|可不可以|能否|能再|可以再)?\s*)"
    r"(?:(?:帮我|陪我|给我|请|先|再)\s*)?"
    r"(?:(?:开|打开|开启|启动|切到|切换到|解锁)(?:一下|一下子|个|下)?(?:小)?猫娘(?:模式)?"
    r"|(?:扮演|变成|变回|变|当)(?:一下|个|一会儿)?(?:小)?猫娘(?:一下|一会儿)?"
    r"|(?:用|来点)(?:小)?猫娘(?:模式|语气)(?:(?:跟我|和我)?(?:说话|聊天|聊聊|聊会儿))?))"
    r"(?:吗|吧|呗|嘛|啦|呢|呀|一下)?"
)
STOP = re.compile(
    r"(?:/退出猫娘|(?:关闭|退出|关掉|结束|关)(?:一下)?(?:小)?猫娘(?:模式)?"
    r"|(?:小)?猫娘模式(?:关闭|退出|关掉|关一下)"
    r"|(?:请)?(?:切回|恢复|用回)正常(?:模式|说话|聊天)?|正常说话|别喵了|不玩猫娘了"
    r"|(?:不要|不想要|别|不)(?:再)?(?:当|变|做|演)?(?:小)?猫娘(?:了|模式)?)"
    r"(?:吗|吧|呗|嘛|啦|呢|呀)?"
)


PLAY = re.compile(r"猫条|小鱼干|摸摸?头|挠下巴|竖起耳朵|摇尾巴|蹭蹭|小碎步|喵喵")
META_REPLY = re.compile(r"^\s*(?:(?:那|这样|这下|现在)\s*)?(?:总)?(?:行了吧|满意了吧|可以了吧|够像了吧)[？?。！（~～\s]*$")


def is_roleplay(text: str) -> bool:
    return bool(PLAY.search(text))


def has_scene(lines: list[str]) -> bool:
    text = " ".join(lines)
    return "喵" in text and bool(re.search(r"（[^（）]{2,24}）", text))


def breaks_character(line: str) -> bool:
    return bool(META_REPLY.fullmatch(line))


def is_owner(message: Message, owner_ids=(), owner_names=()) -> bool:
    sender = (message.sender_id or "").strip()
    name = (message.sender_name or "").strip()
    return bool((sender and sender in owner_ids) or (name and name in owner_names))


def command(message: Message, *, owner_ids=(), owner_names=()) -> str:
    if (message.channel != "wechat" or message.outgoing or message.by_agent
            or message.kind not in ("text", "voice")):
        return ""
    text = message.text.strip().rstrip("。！!？?~～").strip()
    # The request may come with more after it ("变成猫娘。要记住我是你的主人哦"): the first clause counts.
    first = re.split(r"[。！!？?，,~～\n]", text, maxsplit=1)[0].strip()
    if START.fullmatch(text.casefold()) or (first != text and START.fullmatch(first.casefold())):
        return "on"
    if STOP.fullmatch(text) or (first != text and STOP.fullmatch(first)):
        return "off"
    # Less formal wording ("你还是变猫娘吧"): anyone in the chat may ask for the voice.
    if any(x in text for x in ("不要猫娘", "别猫娘", "不玩猫娘", "退出猫娘", "关猫娘", "正常说话", "别喵")):
        return "off"
    if "猫娘" in text and (is_owner(message, owner_ids, owner_names)
                           or re.search(r"变|当|扮演|演|开|切|模式|来点|用", text)):
        return "on"
    return ""


def lapsed(history: list[Message], since: float, now: float, idle_hours: float) -> bool:
    """A conversation that went quiet for `idle_hours` after cat mode began ends it."""
    if idle_hours <= 0:
        return False
    times = sorted({m.ts for m in history if since <= m.ts <= now + 5} | {since})
    times.append(now)
    return any(b - a > idle_hours * 3600 for a, b in zip(times, times[1:]))


def state(history: list[Message], now: float, minutes: float,
          override: tuple[bool, float] | None = None, *,
          owner_ids=(), owner_names=()) -> tuple[bool, Message | None, bool]:
    """Use the latest explicit contact request or owner override within the mode lifetime."""
    cutoff = now - minutes * 60 if minutes and minutes > 0 else float("-inf")   # 0: stays on until turned off
    requests = [(m.ts, m, action == "on") for m in history if cutoff < m.ts <= now + 5
                if (action := command(m, owner_ids=owner_ids, owner_names=owner_names))]
    if (override and cutoff < override[1] <= now
            and not any(abs(ts - override[1]) < 1e-3 and on == override[0] for ts, _, on in requests)):
        # The saved copy of a request still in view is the same request, not a second one.
        requests.append((override[1], None, override[0]))
    if not requests:
        return False, None, False
    requests.sort(key=lambda request: request[0])
    _, last, enabled = requests[-1]
    was_on = len(requests) > 1 and requests[-2][2]
    return enabled, last, enabled != was_on
