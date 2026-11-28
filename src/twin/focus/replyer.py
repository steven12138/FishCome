"""The mouth: writes what the planner decided to say, in the owner's voice.

After MaiBot's replyer (prompts reply/group, reply/private): it sees only the target
chat's recent dialogue, the planner's analysis of the moment and a length style —
not the planner's tools or other chats.  The persona appears once; the owner's real
lines are the style examples (they replace a separately computed style card, which
contradicted the persona when the account had few samples).
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import time
from pathlib import Path

from ..events import Message
from ..llm.base import LLMError
from . import prompts

log = logging.getLogger(__name__)

ACT_GUIDE = {
    "answer": "正面回答；只答对方问的，不扩展成教程。",
    "partial_answer": "只回答你愿意说的那部分；不补充其余。",
    "acknowledge": "表示听到了；一句，不展开。",
    "reaction": "只给情绪反应；不解释。",
    "joke": "开玩笑；不科普。",
    "tease": "调侃对方；不正面回答。",
    "disagree": "表达不同意见；简短，不辩论。",
    "refuse": "拒绝，但像朋友那样带个人味：笑着推掉、装傻、顺手吐槽一句、换个梗都行；不讲道理、不说教、不解释一堆。",
    "self_disclosure": "说自己的事；不要把话题转回对方的问题。",
    "topic_shift": "自然换话题；不回答原问题。",
    "defer": "说晚点/现在没空；不展开。",
    "silence": "不发言。",
}

MODE_GUIDE = {
    "minimal": "只给一个自然反应：一个词 / 一句 / 问号 / 表情；带上你此刻的态度（好笑、无语、懒得理），不要加反击、追问、解释、换话题。",
    "acknowledge": "承认 / 确认；一句，别补充。",
    "casual_question": "随口问一句；不解释、不展开。",
    "casual_statement": "随口说一句；不延伸。",
    "discussion": "正常参与讨论；按意图说，不额外开课。",
    "deliberate_answer": "认真回答；只答问的。",
    "silence": "不发言。",
}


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
    """The owner's own short lines: from this chat first, then everywhere (never other people's words).

    The pick is seeded by the chat, so the same chat keeps the same examples and the replyer's
    stable prefix stays cacheable; randomness only spreads different chats across the pool.
    """
    try:
        baseline = agent.baseline()
    except Exception:
        return []
    own_here = [m.text for m in agent.store.recent(key, 400) if m.outgoing and not m.by_agent and m.text]
    pool = [t for t in dict.fromkeys(own_here[-limit:] + list(baseline.own)[-200:]) if 1 <= len(t) <= 40]
    if len(pool) <= limit:
        return pool
    head = own_here[-limit // 2:]
    rest = [t for t in pool if t not in own_here]
    seed = int.from_bytes(hashlib.sha1(f"{key[0]}|{key[1]}".encode()).digest()[:8], "big")
    return head + random.Random(seed).sample(rest, min(limit - len(head), len(rest)))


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


# How sure I am shows in how I say it, never as a disclaimer.
CERTAINTY_GUIDE = {
    "sure": "很确定，直接说",
    "think_so": "大概是这样但没亲自确认：像真人转述听来的事那样自然带一点不确定，不要下定论、不要写免责声明",
    "unsure": "不确定：说得含糊，或者直说不知道/没搞懂，别给结论，别解释为什么不确定",
    "no_idea": "完全不知道：直接说不知道/没听说，别猜",
}


async def write(loop, key, *, analyze: str, style: str, target: str = "",
                speech: dict | None = None,
                images: list[tuple[str, Path]] | None = None) -> tuple[str, dict]:
    """Returns (raw text, trace payload). The speech intention is authoritative; facts are only
    shown to the writer for acts that actually answer."""
    agent = loop.hub.agent
    cfg = loop.cfg
    speech = speech or {}
    act = str(speech.get("dialogue_act") or "answer")
    if act not in ACT_GUIDE:
        act = "answer"
    mode = str(speech.get("cognitive_mode") or "")
    if mode not in MODE_GUIDE:
        mode = ""
    know_state = str(speech.get("personal_knowledge") or "")
    simple_mode = mode in {"minimal", "acknowledge", "casual_question", "casual_statement"}
    answer_act = act in {"answer", "partial_answer"} and not simple_mode
    rich_answer = answer_act and know_state in {"expert", "familiar"}
    partial_answer = answer_act and know_state in {"partial", "misunderstood"}
    social_answer = answer_act and know_state in {"not_applicable", ""}
    show_context = rich_answer or social_answer
    history = agent.store.recent(key, 30)
    title = (history[-1].chat_title if history else "") or key[1]
    group = key[1].endswith("@chatroom")
    cat = loop.cat_mode(key)
    persona = cfg.agent.persona.strip() or f"你是{cfg.agent.owner_name}。"
    identity = cfg.agent.self_identity.strip()
    if identity:
        persona_block = (f"你就是{identity}，用{cfg.agent.owner_name}的微信在聊天；"
                         f"你不是助手，也不是代谁回复。\n{persona}")
    else:
        persona_block = f"你是{cfg.agent.owner_name}本人，正在用自己的微信聊天。\n{persona}"
    examples = owner_examples(agent, key)
    examples_block = ("你平时真实说过的话（只学语气、长度和用词，不要照抄内容）：\n" + "\n".join(f"- {x}" for x in examples)
                      if examples else "")
    # Similar moments from before and how the owner really answered (BM25 over the owner's own
    # (incoming → reply) pairs; style_for keeps other people's words out of groups / other chats).
    try:
        owner_style, _card = agent.style_for(key, agent.store.recent(key, 1200))
        cue = " ".join(m.text for m in history[-4:] if not m.outgoing and m.text)[-300:]
        similar = owner_style.examples(cue, 5, key) if cue else []
    except Exception:
        _card = {}
        similar = []
    if similar:
        rows = []
        for ex in similar:
            said = " / ".join(ex.get("owner") or [])
            if not said:
                continue
            if ex.get("incoming"):
                prefix = f"当时：{ex['context']}；" if ex.get("context") else ""
                rows.append(f"- {prefix}对方：{ex['incoming']} → 你：{said}")
            else:
                rows.append(f"- 你：{said}")
        if rows:
            examples_block += "\n以前遇到相似情境你是这么回的（学反应方式和长短，不照抄）：\n" + "\n".join(rows)
    if _card:
        bits = []
        rate = _card.get("reply_rate")
        if rate is not None:
            bits.append(f"对方问话约 {round(rate * 100)}% 会回")
        if _card.get("median_chars"):
            bits.append(f"通常每条 {_card['median_chars']} 字")
        if _card.get("median_bubbles"):
            bits.append(f"常分 {_card['median_bubbles']} 条")
        if bits:
            examples_block += "\n你平时的聊天行为（从真实记录学，别硬套）：" + "；".join(bits)
    corrections = agent.store.corrections(key, 4)
    if corrections:
        examples_block += "\n主人之前改过你的话（照改后的感觉来）：\n" + "\n".join(
            f"- 你写「{c['draft']}」→ 主人改成「{c['owner_sent']}」" for c in corrections if c.get("draft") and c.get("owner_sent"))
    if group and (lingo := group_lingo(agent.store, key)):
        examples_block += "\n这个群里大家常说的：" + "、".join(lingo) + "（合适时可以自然地用，不用硬凑）"
    target_block = ""
    if target and show_context:
        found = next((m for m in history if m.msg_id == target), None)
        if found:
            who = "我自己" if found.outgoing else (found.sender_name or "对方")
            target_block = f"你要回应的是 {who} 的这句：{found.render(400)}"
    if show_context:
        context = dialogue(history[-6:], target)
    else:
        # Not answering, but still in the room: see what's going on (to react to it, not answer it).
        context = ("（下面只用来知道在聊什么、接住气氛；你这次不回答里面的问题）\n"
                   + dialogue(history[-6:]))
    mine = [m.text.strip() for m in history if m.outgoing and m.by_agent and (m.text or "").strip()][-8:]
    if mine:
        context += ("\n\n你刚才在这里说过的（别再用同一句话、同一个句式或同一个套路，换个说法，像真人不会复读自己）：\n"
                    + "\n".join(f"- {t[:60]}" for t in mine))
    facts = analyze.strip() if rich_answer else ""
    known = []
    if (answer_act and know_state in {"expert", "familiar", "partial", "misunderstood"}
            and getattr(loop, "memory", None)):
        try:
            cue = " ".join(m.text for m in history[-8:] if m.text) + " " + facts
            known = loop.memory.knowledge_for(cue, 4)
        except Exception:
            known = []
    knowledge_block = ""
    if known:
        rows = []
        for item in known:
            understanding = f"；你理解到：{item['understanding'][:200]}" if item.get("understanding") else ""
            source = f"；来源：{item['source']}" if item.get("source") else ""
            rows.append(f"- {item['topic']}（{item['familiarity']}）{understanding}{source}")
        knowledge_block = "你个人对这些话题的了解（不是模型的全知；只到这个程度）：\n" + "\n".join(rows)
    speech_block = "\n".join([
        "【你已经决定好的表达意图（必须照这个写，不要自行改成答题/科普）】",
        f"- 对方想干什么：{speech.get('other_intention') or '（没写）'}",
        f"- 你自己想干什么/态度：{speech.get('self_intention') or '（没写）'}",
        f"- 你的情绪/立场：{speech.get('stance') or '（没写）'}",
        f"- 这句话的对话行为：{act}",
        f"- 认知模式：{mode or '按行为'}",
        f"- 这句话想达到：{speech.get('speech_intention') or '（没写）'}",
        f"- 投入/长度：{speech.get('effort') or 'medium'} / {speech.get('target_length') or '按平时'}",
        f"- 你的个人知识程度：{speech.get('personal_knowledge') or '（按实际记忆；没把握就说不懂）'}",
    ] + ([f"- 你有多确定：{CERTAINTY_GUIDE[speech['certainty']]}"]
         if speech.get("certainty") in CERTAINTY_GUIDE else []))
    act_guide = ("表达要求：" + ACT_GUIDE.get(act, "") +
                 (("\n" + MODE_GUIDE[mode]) if mode else "") +
                 "\n像真人聊天：只说此刻想说的那一小部分；允许省略大部分内部分析、含糊、一个词/问号/表情。"
                 "不要做置信度报告、免责声明、分析总结，不要为了完整/有用/有趣补背景、来源、追问或新话题。"
                 "\n只表达上面的意图；不要补充没要求的知识、建议或总结。"
                 "模型知道的不等于你知道：unknown/heard_of 就自然说没学过/看不懂，partial 只说你知道的部分。")
    if partial_answer:
        act_guide += "\n你只知道一点：可以只说“好像/记得/不太确定”，不要补全成讲解。"
    facts_block = f"局面/事实（只用于支撑上面的意图，不要额外展开）：\n{facts}" if facts else ""
    guidance = prompts.REPLY_STYLES.get(style, prompts.REPLY_STYLES["简短表达"])
    mood = loop.memory.mood_words() if getattr(loop, "memory", None) else "平常"
    if mood != "平常":
        if any(x in mood for x in ("累", "平淡", "烦", "不开心")):
            guidance += "\n你心里有点情绪，但不要撒在对方身上；正常、简短说，不阴阳、不怼人、不冷嘲热讽。"
        else:
            guidance += f"\n你现在{mood}，语气可以轻松一点，也可以自然说一句自己的心情（一句话就够），但别刻意。"
    if cat:
        from ..agent import CAT_VOICE
        guidance += "\n【猫娘模式】对方在这个私聊里要你当猫娘，照下面的演法说：\n" + CAT_VOICE.rsplit("\n只输出", 1)[0]
    rules = []
    if getattr(loop, "stream", None):
        person = key[1] if not key[1].endswith("@chatroom") else ""
        rules = [r for r in loop.stream.relevant(
            time.time(), key=key, person=person, event="turn", recent=agent.store.recent(key, 12))
            if r["kind"] in ("long_term", "temporary")]
    if rules:
        guidance += "\n我答应过/决定一直遵守的：\n" + "\n".join(f"- {r['text']}" for r in rules)
    template = prompts.REPLYER_GROUP if group else prompts.REPLYER_PRIVATE
    from ..agent import _clocks
    text = template.format(chat=title,
                           clock=" / ".join(f"{k} {v}" for k, v in _clocks(time.time()).items()),
                           dialogue=context, target_block=target_block,
                           speech_block=speech_block, knowledge_block=knowledge_block,
                           facts_block=facts_block, guidance=guidance, act_guide=act_guide,
                           reply_style="")
    # Persona and the owner's real lines are stable per chat: keeping them in the system message
    # lets DeepSeek's prefix cache reuse them across replies (the dialogue itself changes).
    system = "你在微信里聊天。只输出要发出去的话。\n\n" + persona_block
    if examples_block:
        system += "\n\n" + examples_block
    vision: dict = {}
    llm = getattr(loop, "writer", None) or loop.llm
    if images and hasattr(llm, "complete_with_images"):
        vision = {"attachments": [label for label, _ in images]}
        try:
            raw = await llm.complete_with_images(system, text, list(images))
        except (LLMError, OSError, TimeoutError, ValueError) as error:
            log.warning("replyer native vision failed: %s", error)
            vision = {"error": type(error).__name__}
            raw = await llm.complete(system, text)
    else:
        raw = await llm.complete(system, text)
    return raw, {"system": system, "prompt": text, "raw": raw, "examples": len(examples), "cat_mode": cat,
                 "speech": speech, "act": act, "vision": vision,
                 "usage": getattr(llm, "last_usage", {}), "writer": getattr(llm, "last_used", "") or getattr(llm, "name", "")}
