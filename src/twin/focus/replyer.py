"""The mouth: writes what the planner decided to say, in the owner's voice.

After MaiBot's replyer (prompts reply/group, reply/private): it sees only the target
chat's recent dialogue, the planner's analysis of the moment and a length style —
not the planner's tools or other chats.  The persona appears once; the owner's real
lines are the style examples (they replace a separately computed style card, which
contradicted the persona when the account had few samples).
"""

from __future__ import annotations

import json
import random
import time

from ..events import Message
from . import prompts


def dialogue(messages: list[Message], target: str = "") -> str:
    lines = []
    for m in messages:
        who = "我" if m.outgoing else (m.sender_name or "对方")
        stamp = time.strftime("%H:%M", time.localtime(m.ts))
        quote = f"（回复 {m.quote[:100]}）" if m.quote else ""
        mark = " ←要回应的这条" if target and m.msg_id == target else ""
        lines.append(f"[{stamp}] {who}{quote} 说：{m.render(600)}{mark}")
    return "\n".join(lines)


def owner_examples(agent, key, limit: int = 14) -> list[str]:
    """The owner's own short lines: from this chat first, then everywhere (never other people's words)."""
    try:
        baseline = agent.baseline()
    except Exception:
        return []
    own_here = [m.text for m in agent.store.recent(key, 400) if m.outgoing and not m.by_agent and m.text]
    pool = [t for t in dict.fromkeys(own_here[-limit:] + list(baseline.own)[-200:]) if 1 <= len(t) <= 40]
    if len(pool) <= limit:
        return pool
    return own_here[-limit // 2:] + random.sample([t for t in pool if t not in own_here], limit - len(own_here[-limit // 2:]))


def group_lingo(store, key, limit: int = 12) -> list[str]:
    """Short expressions other members keep using in this group (picked up like a person would)."""
    from collections import Counter
    counts: Counter = Counter()
    speakers: dict[str, set] = {}
    for m in store.recent(key, 400):
        if m.outgoing or m.kind != "text":
            continue
        text = (m.text or "").strip()
        if 1 <= len(text) <= 8 and not text.startswith(("@", "http")):
            counts[text] += 1
            speakers.setdefault(text, set()).add(m.sender_id)
    # Said repeatedly, and by more than one person: the group's lingo, not one person's line.
    return [t for t, n in counts.most_common(60) if n >= 3 and len(speakers.get(t, ())) >= 2][:limit]


async def write(loop, key, *, analyze: str, style: str, target: str = "") -> tuple[str, dict]:
    """Returns (raw text, trace payload)."""
    agent = loop.hub.agent
    cfg = loop.cfg
    history = agent.store.recent(key, 30)
    title = (history[-1].chat_title if history else "") or key[1]
    group = key[1].endswith("@chatroom")
    cat = loop.cat_mode(key)
    persona = cfg.agent.persona.strip() or f"你是{cfg.agent.owner_name}。"
    persona_block = f"你是{cfg.agent.owner_name}本人，正在用自己的微信聊天。\n{persona}"
    examples = owner_examples(agent, key)
    examples_block = ("你平时真实说过的话（只学语气、长度和用词，不要照抄内容）：\n" + "\n".join(f"- {x}" for x in examples)
                      if examples else "")
    # Similar moments from before and how the owner really answered (BM25 over the owner's own
    # (incoming → reply) pairs; style_for keeps other people's words out of groups / other chats).
    try:
        style, _card = agent.style_for(key, agent.store.recent(key, 1200))
        cue = " ".join(m.text for m in history[-4:] if not m.outgoing and m.text)[-300:]
        similar = style.examples(cue, 5, key) if cue else []
    except Exception:
        similar = []
    if similar:
        rows = []
        for ex in similar:
            said = " / ".join(ex.get("owner") or [])
            if not said:
                continue
            rows.append(f"- 对方：{ex['incoming']} → 你：{said}" if ex.get("incoming") else f"- 你：{said}")
        if rows:
            examples_block += "\n以前遇到差不多的话你是这么回的（学回法和长短，不照抄）：\n" + "\n".join(rows)
    corrections = agent.store.corrections(key, 4)
    if corrections:
        examples_block += "\n主人之前改过你的话（照改后的感觉来）：\n" + "\n".join(
            f"- 你写「{c['draft']}」→ 主人改成「{c['owner_sent']}」" for c in corrections if c.get("draft") and c.get("owner_sent"))
    if group and (lingo := group_lingo(agent.store, key)):
        examples_block += "\n这个群里大家常说的：" + "、".join(lingo) + "（合适时可以自然地用，不用硬凑）"
    target_block = ""
    if target:
        found = next((m for m in history if m.msg_id == target), None)
        if found:
            who = "我自己" if found.outgoing else (found.sender_name or "对方")
            target_block = f"你要回应的是 {who} 的这句：{found.render(400)}"
    guidance = prompts.REPLY_STYLES.get(style, prompts.REPLY_STYLES["简短表达"])
    mood = loop.memory.mood_words() if getattr(loop, "memory", None) else "平常"
    if mood != "平常":
        guidance += f"\n你现在{mood}，语气里可以带一点，但别刻意。"
    if cat:
        from ..agent import CAT_VOICE
        guidance += "\n【猫娘模式】对方在这个私聊里要你当猫娘，照下面的演法说：\n" + CAT_VOICE.rsplit("\n只输出", 1)[0]
    template = prompts.REPLYER_GROUP if group else prompts.REPLYER_PRIVATE
    from ..agent import _clocks
    text = template.format(persona_block=persona_block, examples_block=examples_block, chat=title,
                           clock=" / ".join(f"{k} {v}" for k, v in _clocks(time.time()).items()),
                           dialogue=dialogue(history, target), target_block=target_block,
                           analyze=analyze.strip(), guidance=guidance, reply_style="")
    raw = await loop.llm.complete("你在微信里聊天。只输出要发出去的话。", text)
    return raw, {"prompt": text, "raw": raw, "examples": len(examples), "cat_mode": cat}
