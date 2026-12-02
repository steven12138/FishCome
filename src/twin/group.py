"""Dynamic relevance for group conversations.

Group chats are noisy.  Mentioning the owner is a strong signal, but people also
ask the room a question, continue a thread the owner was part of, or call the
agent by name. Scoring finds entry points; adjacent lines in a live exchange
can join the same turn even when they address a different speaker.

The default ``mentions`` mode preserves the old conservative behaviour.  Set a
group to ``relevant`` to let the score decide.  ``observe`` and ``off`` keep the
message in the local transcript but never wake the agent.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

SPOKEN = ("text", "voice")   # a transcribed voice message is someone talking

from .config import Config
from . import smileys
from .events import Message

EMOJI = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF]")
QUESTION = re.compile(r"[?？]|(?:吗|呢|怎么|为什么|为啥|多少|几点|哪儿|哪里|谁|"
                      r"有没有|是不是|能不能|可以吗)[\s。！？!?…~～]*$")
DIRECT_GROUP = re.compile(r"^(?:有人|有人吗|谁在|谁|大家|有没有人|哪位|请问)")
MENTION = re.compile(r"@([^\s@]{1,32})")
SHORT_ACK = re.compile(r"^(?:嗯+|哦+|好+|好的|行|ok|收到|哈哈+|草|笑死|6+|"
                       r"可以有|可以)[。！？!?…~～]*$", re.I)
PUNCT = re.compile(r"[\s。！？!?…~～,.，、;；:：\"'“”‘’()（）]+")
EXCHANGE_GAP = 20.0


@dataclass(frozen=True)
class Relevance:
    score: float
    wake: bool
    mode: str
    reasons: tuple[str, ...]
    features: dict


def _bigrams(text: str) -> set[str]:
    compact = "".join(char for char in text.casefold() if not PUNCT.match(char))
    return {compact[index:index + 2] for index in range(max(0, len(compact) - 1))}


def _overlap(left: str, right: str) -> float:
    a, b = _bigrams(left), _bigrams(right)
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _names(message: Message, cfg: Config) -> set[str]:
    contact = cfg.contacts.get(":".join(message.key), {})
    names = set()
    owner = (cfg.agent.owner_name or "").strip()
    if owner and owner not in {"我", "本人", "自己"}:
        names.add(owner.casefold())
    for alias in contact.get("aliases", []) or []:
        if str(alias).strip():
            names.add(str(alias).strip().casefold())
    return names


def _agent_names(message: Message, cfg: Config) -> set[str]:
    contact = cfg.contacts.get(":".join(message.key), {})
    return {str(name).strip().casefold()
            for name in (contact.get("agent_names") or ["twin", "小助手", "助手"])
            if str(name).strip()}


def batch_group_turn(cfg: Config, message: Message) -> bool:
    contact = cfg.contacts.get(":".join(message.key), {})
    mode = str(contact.get("group_mode", cfg.groups.mode)).lower()
    return message.channel == "wechat" and message.is_group and mode == "relevant"


def evaluate(message: Message, history: list[Message], cfg: Config) -> Relevance:
    """Score whether a group message concerns the owner or the agent."""
    contact = cfg.contacts.get(":".join(message.key), {})
    mode = str(contact.get("group_mode", cfg.groups.mode)).lower()
    threshold = float(contact.get("group_threshold", cfg.groups.threshold))
    text = message.text.strip()
    now = message.ts
    prior = [item for item in history if item.msg_id != message.msg_id and item.ts <= now]
    owner_messages = [item for item in prior if item.outgoing and not item.by_agent]
    agent_messages = [item for item in prior if item.outgoing and item.by_agent]

    score = 0.0
    reasons: list[str] = []
    features: dict = {}

    def add(points: float, reason: str):
        nonlocal score
        score += points
        if reason:
            reasons.append(reason)

    direct = bool(message.mentions_me or message.reply_to_me)
    if direct:
        add(6, "直接点名或回复本人")
    names = _names(message, cfg)
    agents = _agent_names(message, cfg)
    folded = text.casefold()
    name_hit = any(name and name in folded for name in names)
    agent_hit = any(name and name in folded for name in agents)
    if name_hit:
        add(4, "提到本人名字")
    if agent_hit:
        add(4, "提到 agent 名字")

    question = bool(QUESTION.search(text))
    direct_group = bool(DIRECT_GROUP.search(text))
    if question:
        add(1.5, "是问句")
    if direct_group:
        add(2, "是在问群里的人")

    owner_last = max((item.ts for item in owner_messages), default=0)
    agent_last = max((item.ts for item in agent_messages), default=0)
    owner_active = (now - owner_last) if owner_last else None
    if owner_active is not None and 0 <= owner_active <= 600:
        add(1.5, "本人十分钟内在这个群说过话")
    elif owner_active is not None and 0 <= owner_active <= 1800:
        add(0.5, "本人半小时内在这个群说过话")

    topic_overlap = 0.0
    for item in owner_messages[-5:]:
        topic_overlap = max(topic_overlap, _overlap(text, item.text))
    if topic_overlap >= 0.35:
        add(3, "和本人刚聊的话题高度重合")
    elif topic_overlap >= 0.18:
        add(2, "和本人刚聊的话题有重合")

    consecutive = 0
    for item in reversed(prior):
        if item.outgoing:
            break
        consecutive += 1

    # The owner spoke last and only a couple of others have spoken since: this
    # message most likely continues the exchange the owner is part of (e.g. a
    # plan they said they would think about), even without shared words.
    thread = bool(prior and owner_last and consecutive <= 2 and 0 <= now - owner_last <= 3 * 3600
                  and any(item.outgoing and not item.by_agent for item in prior[-3:]))
    if thread:
        add(2, "接着本人参与的那段对话")

    # Right after something we just said ("？", "啥意思", a short reaction): it is aimed at us.
    responding = bool(prior and prior[-1].outgoing and 0 <= now - prior[-1].ts <= 300
                      and (len(text) <= 12 or question))
    responding_agent = responding and prior[-1].by_agent
    if responding:
        add(6, "在接我刚说的话（可能要解释一下）")
    if consecutive >= 8:
        add(-3, "连续多人发言，像旁支聊天")
    elif consecutive >= 4:
        add(-1.5, "已有多人连续接话")

    rate = sum(1 for item in prior if 0 <= now - item.ts <= 60)
    if rate >= 12:
        add(-2, "群里刷屏很快")
    elif rate >= 6:
        add(-1, "群里消息偏密")

    cleaned = PUNCT.sub("", EMOJI.sub("", smileys.strip(text)))
    emoji_only = not cleaned and bool(text)
    if emoji_only:
        add(-2, "只有表情或标点")
    if SHORT_ACK.match(text):
        add(-1.5, "短促应和")

    mentioned_others = bool(MENTION.findall(text))
    if mentioned_others and not direct and not name_hit and not agent_hit:
        add(-2, "在 @ 别人")

    if message.kind not in SPOKEN:
        add(-3, "不是文本消息")

    # Someone whose message the owner recently quoted gets a close look,
    # even when they return with a short comment or an in-joke.
    last_from_sender = [m for m in prior if m.sender_id == message.sender_id and not m.outgoing]
    previous_texts = {m.text for m in last_from_sender}
    quoted_participant = bool(
        thread and owner_active is not None and owner_active <= 1800
        and any(m.quote and 0 <= now - m.ts <= 1800
                and re.split(r"[:：]\s+", m.quote, maxsplit=1)[-1].strip() in previous_texts
                for m in owner_messages[-5:])
    )

    # After a reply to our account, a nearby message about the same exchange
    # can be worth answering even if it has no quote or question mark.
    ongoing = bool(
        message.kind in SPOKEN and not mentioned_others and cleaned and not SHORT_ACK.match(text)
        and agent_last and 0 <= now - agent_last <= 120
        and any((m.reply_to_me or m.mentions_me) and 0 <= now - m.ts <= 120 for m in prior[-6:])
        and (name_hit or agent_hit or question
             or any(_overlap(text, m.text) >= 0.18 for m in prior[-4:]))
    )
    same_peer_followup = bool(
        cfg.agent.natural_replies and agent_last and 0 <= now - agent_last <= 120
        and message.kind in SPOKEN and cleaned and not mentioned_others and not SHORT_ACK.match(text)
        and any(not m.outgoing and m.sender_id == message.sender_id and 0 <= agent_last - m.ts <= 120
                for m in prior[-6:])
    )
    ongoing = ongoing or same_peer_followup
    if ongoing:
        add(3, "接着刚才在群里和本人账号的对话")
    if quoted_participant and cleaned and message.kind in SPOKEN and not mentioned_others and not SHORT_ACK.match(text):
        add(2, "是本人刚引用过的群友")

    cooldown = cfg.groups.cooldown_minutes * 60
    if (agent_last and 0 <= now - agent_last <= cooldown
            and not (direct or name_hit or agent_hit or ongoing)):
        add(-2, "agent 刚在这个群说过话")

    features.update({
        "direct": direct, "name_hit": name_hit, "agent_hit": agent_hit,
        "question": question, "direct_group": direct_group,
        "topic_overlap": round(topic_overlap, 3),
        "owner_active_seconds": round(owner_active, 1) if owner_active is not None else None,
        "consecutive_others": consecutive, "owner_thread": thread, "responding_to_me": responding, "messages_per_minute": rate,
        "emoji_only": emoji_only, "mentioned_others": mentioned_others,
        "kind": message.kind, "mode": mode, "threshold": threshold, "ongoing": ongoing,
        "quoted_participant": quoted_participant,
    })

    if mode == "relevant":
        wake = direct or responding or ongoing or (score >= threshold and message.kind in SPOKEN)
    elif mode == "mentions":
        wake = direct or responding_agent
    else:  # observe / off / unknown conservative default
        wake = False
    return Relevance(round(score, 2), wake, mode, tuple(dict.fromkeys(reasons)), features)
