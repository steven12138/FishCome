"""Starting conversations: the agent messages someone on its own.

A person does not only answer. They see something fun and send it to the
friend who would like it, remember they promised to tell someone something,
or just poke a close friend they have not talked to in a while. `consider`
runs at natural moments of the agent's day (picking up the phone, finishing a
browse) and:

1. gathers candidates — close private contacts (from the owner's real
   history), with what was last said, how long ago, relationship memory, and
   any open promise in the owner's last words;
2. asks the model whether anything is genuinely worth sending now, to whom,
   and writes it in the owner's voice (a finding from browsing can be shared
   with its link);
3. sends through the normal delivery path (previews when dry_run is on), and
   records the turn so the console shows it with its reasoning.

Limits: a few per day, one per person per day, never while asleep, private
chats only unless the owner engaged a group.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from uuid import uuid4

from .agent import fresh_lines
from .channels.base import DeliveryError
from .events import Message

log = logging.getLogger(__name__)

PROMPT = """你在替主人决定：此刻要不要主动给谁发消息。像主人本人那样，只在真有理由时才发：
看到了对方会感兴趣的好玩东西（finding）、之前答应过要跟对方说的事（看 last_owner 里的“明天和您说”之类）、
很熟的人很久没聊而且有自然的话头。没有好理由就不发，宁可不发。不要群发式问候，不要“在吗”“最近怎么样”这类空话。
可以说刚看到公开资料，但别编自己的经历、已经做过的事和承诺。最近发过同一个问题或梗，就等对方接。
mind 是你自己连续的思路（最近在各个聊天里听到、说过、在做什么，和答应过还没办的事 open_threads）：
主动找人要和它一致——刚说过的话别再说一遍，答应过的事优先去办，别人私聊里的私事不带给第三个人。
语气、长度、标点照 persona 和 samples（主人真发给这个人的话）。分享东西时可以带上链接，一两句就够。
只输出 JSON：{"send": false} 或 {"send": true, "index": 0, "why": "简短理由", "lines": ["第一条", "第二条"]}。"""


JOIN = """主人让你现在参与这个群的讨论，替主人主动说话。看 recent（群里最近的聊天）和 last_lines：
recent 里 “主人” 说的话就是你自己刚说的：别接着自己的话往下圆、别重复自己的意思、别回应自己；要接就接别人最近说的。
从最新还在聊的话题里找一个自然可接的点。可以补信息或随口问一句。不要重复近期群里已经问过的问题，不猜别人的处境，不编造自己的经历。
如果只剩旧话题或重复发言，就返回空 lines。mind 是你自己连续的思路，在群里说的要和你在别的聊天里说过的一致，别把私聊里别人的私事带到群里。
像主人在群里平时那样说话：短、口语、照 persona，别自我介绍，别说“大家好”，别总结，别提到自己是被叫来的。
只输出 JSON：{"lines": ["第一条", "第二条"], "why": "一句话"}，一到三条。"""


def _candidates(hub, limit: int = 12) -> list[dict]:
    store = hub.agent.store
    # On the agent's own account (self_identity set) everything it said is its own conversation;
    # on the owner's account only the owner's hand-written lines show who the owner is close to.
    own_account = bool(hub.agent.cfg.agent.self_identity.strip())
    mine = "" if own_account else "AND NOT json_extract(payload,'$.by_agent') "
    rows = store.db.execute(
        "SELECT chat, count(*) AS own, max(ts) AS last FROM messages WHERE channel='wechat' "
        "AND json_extract(payload,'$.outgoing') " + mine +
        "GROUP BY chat ORDER BY own DESC LIMIT 60").fetchall()
    owners = set(hub.agent.cfg.agent.owner_ids)
    channel = hub.channels.get("wechat")
    out = []
    for chat, own, _ in rows:
        key = ("wechat", chat)
        if channel is None or not channel.allows(chat) or chat.endswith("@chatroom"):
            continue
        if chat == hub.agent.cfg.wechat.sandbox_chat or store.muted(key) or store.owner_paused_until(key):
            continue
        recent = store.recent(key, 12)
        if not recent:
            continue
        last = recent[-1]
        if not last.outgoing and time.time() - last.ts < 3 * 86400:
            continue  # they spoke last and recently: answering is the reply loop's job
        owner_last = [m.text for m in recent if m.outgoing and (own_account or not m.by_agent)][-3:]
        out.append({
            "index": len(out), "chat": chat, "title": last.chat_title or chat,
            "since_last_hours": round((time.time() - last.ts) / 3600, 1),
            "last_lines": [("agent" if m.by_agent else ("主人" if m.outgoing else "对方")) + ": " + m.text[:60] for m in recent[-6:]],
            "last_owner": owner_last,
            "relationship": (("【主人】最亲近的人；" if chat in owners else "")
                             + (store.impression(key) or {}).get("text", ""))[:300],
            "samples": owner_last,
        })
        if len(out) >= limit:
            break
    out.sort(key=lambda c: c["chat"] not in owners)      # the closest person comes to mind first
    for i, c in enumerate(out):
        c["index"] = i
    return out


class Initiative:
    def __init__(self, hub, per_day: int = 5):
        self.hub = hub
        self.per_day = per_day
        self.sent: list[tuple[float, str]] = []
        self.log: list[dict] = []
        self.last_thought = 0.0     # focus mode: when the urge last became a thought (not a send)

    def _note(self, reason: str, outcome: str, **extra):
        self.log.append({"ts": time.time(), "reason": reason, "outcome": outcome, **extra})
        del self.log[:-100]

    def proactive_sent(self, chat: str):
        """The main loop spoke first in a chat (nobody was waiting): one of today's initiatives."""
        self.sent.append((time.time(), chat))
        self._note("主循环主动开口", "发了", to=chat)

    def _allowed_today(self, chat: str | None = None) -> bool:
        day = time.time() - 86400
        self.sent = [(t, c) for t, c in self.sent if t > day]
        if len(self.sent) >= self.per_day:
            return False
        return chat is None or all(c != chat for _, c in self.sent)

    async def consider(self, reason: str, finding: dict | None = None):
        life = getattr(self.hub, "life", None)
        if life and life.resting:
            return
        focus = getattr(self.hub, "focus", None)
        if focus is None and self.hub.mind.queue:
            return
        if focus is not None and (focus.busy or any(focus.pending.values())
                                  or time.time() - self.last_thought < 40 * 60):
            return      # mid-conversation, or just thought about it: the urge waits
        if not self._allowed_today():
            self._note(reason, "今天主动发的够多了")
            return
        candidates = [c for c in _candidates(self.hub) if self._allowed_today(c["chat"])]
        if not candidates:
            self._note(reason, "没有合适的人")
            return
        if focus is not None:
            # One person, one loop: the urge to reach out is a thought in the main loop.
            # Only real sends count against the day (focus.reply records them via proactive_sent).
            people = []
            for c in candidates[:8]:
                key = tuple(c["chat"]) if isinstance(c["chat"], (list, tuple)) else ("wechat", c["chat"])
                people.append(f"- 「{c['title']}」(chat={focus.ids.of(key)})：{c.get('relationship', '')[:80]}"
                              f" 最近：{' / '.join(str(x) for x in (c.get('last_lines') or [])[-2:])[:120]}")
            seen = f"\n刚看到的：{json.dumps(finding, ensure_ascii=False)[:400]}" if finding else ""
            today = len(self.sent)
            focus.internal(f"{reason}。想想要不要主动找谁聊几句：分享刚看到/想到的、接上次没聊完的、"
                           f"去办答应过的事，或者就是想找熟人说两句；要分享的东西先读完原文、确定有意思再发；没有想说的就不说"
                           f"（今天已主动找过 {today} 次，最多 {self.per_day} 次）{seen}\n"
                           "可以找的人：\n" + "\n".join(people), None)
            self.last_thought = time.time()
            self._note(reason, "想了想要不要找人（交给主循环）", candidates=[c["title"] for c in candidates][:6])
            return
        agent = self.hub.agent
        from .life import TracedLLM
        turn = uuid4().hex
        agent.store.trace(turn, ("life", "self"), "turn_start", {"life": "initiative", "reason": f"想主动找人：{reason}"})
        traced = TracedLLM(agent.llm, agent.store, turn, label="要不要主动找人")
        stream = getattr(self.hub, "stream", None)
        prompt = {"reason": reason, "now": time.strftime("%Y-%m-%d %H:%M %a"),
                  "persona": agent.cfg.agent.persona, "finding": finding,
                  "mind": stream.context() if stream else None,   # what this one person has been doing and saying
                  "candidates": [{k: v for k, v in c.items() if k != "chat"} for c in candidates]}
        try:
            raw = await asyncio.wait_for(traced.complete(PROMPT, json.dumps(prompt, ensure_ascii=False)), 60)
            raw = raw.strip().removeprefix("```json").removesuffix("```").strip()
            data = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
        except Exception as error:
            log.warning("initiative: decision failed (%s)", type(error).__name__)
            self._note(reason, f"决策失败 {type(error).__name__}")
            return
        if not data.get("send"):
            log.info("initiative: nothing worth sending (%s)", reason)
            agent.store.trace(turn, ("life", "self"), "turn_end", {"status": "complete", "action": "initiative",
                                                                   "summary": "想了想，没什么值得发的"})
            self._note(reason, "想了想，没什么值得发的", candidates=[c["title"] for c in candidates][:6],
                       finding=(finding or {}).get("quote", "")[:120] if finding else "")
            return
        index = data.get("index")
        lines = [str(x).strip() for x in data.get("lines", []) if str(x).strip()][:3]
        markers = agent.cfg.agent.foreign_ai_markers
        lines = [line for line in lines if not any(m in line for m in markers)]
        if type(index) is not int or not 0 <= index < len(candidates) or not lines:
            return
        target = candidates[index]
        if agent.cfg.agent.self_review:
            from .agent import Scene
            from .memory.style import Style
            scene = Scene({"incoming": [{"who": target["title"]}], "group": False,
                           "relationship": target["relationship"], "history": target["last_lines"],
                           "looked_up": [{"tool": "finding", "found": finding}] if finding else []},
                          Style(), turn, ("life", "self"), False)
            lines = await agent.review(scene, lines, 3, lenient=True)
            if not lines:
                self._note(reason, "写好了又觉得不该发", to=target["title"])
                return
        agent.store.trace(turn, ("life", "self"), "turn_end", {"status": "complete", "action": "initiative",
                                                               "summary": f"发给 {target['title']}：{' / '.join(lines)}"})
        await self._send(target, lines, str(data.get("why", ""))[:120], reason, prompt, background=True)

    async def join_group(self, key: tuple[str, str]):
        """Owner pressed 参与讨论: say something in this group now."""
        agent, store = self.hub.agent, self.hub.agent.store
        recent = store.recent(key, 30)
        if store.muted(key) or not recent or time.time() - recent[-1].ts > 30 * 60:
            return
        title = next((m.chat_title for m in reversed(recent) if m.chat_title), key[1])
        finding = store.db.execute("SELECT topic, payload FROM findings ORDER BY ts DESC LIMIT 1").fetchone()
        stream = getattr(self.hub, "stream", None)
        prompt = {"group": title, "now": time.strftime("%Y-%m-%d %H:%M %a"),
                  "persona": agent.cfg.agent.persona, "interests": agent.topics()[:8],
                  "mind": stream.context() if stream else None,
                  "finding": json.loads(finding[1]) if finding else None,
                  "recent": [("主人" if m.outgoing and not m.by_agent else ("agent" if m.by_agent else m.sender_name))
                             + ": " + m.text[:80] for m in recent[-20:] if m.text],
                  "last_lines": [m.text for m in recent if m.outgoing and not m.by_agent][-5:]}
        from .life import TracedLLM
        turn = uuid4().hex
        store.trace(turn, ("life", "self"), "turn_start", {"life": "initiative", "reason": f"主人让我参与「{title}」的讨论"})
        try:
            raw = await asyncio.wait_for(TracedLLM(agent.llm, store, turn, label="参与群聊").complete(
                JOIN, json.dumps(prompt, ensure_ascii=False)), 60)
            raw = raw.strip().removeprefix("```json").removesuffix("```").strip()
            data = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
        except Exception as error:
            log.warning("join group failed (%s)", type(error).__name__)
            self._note(f"参与「{title}」", f"失败 {type(error).__name__}")
            return
        markers = agent.cfg.agent.foreign_ai_markers
        lines = [str(x).strip() for x in data.get("lines", []) if str(x).strip()
                 and not any(m in str(x) for m in markers)][:3]
        if lines and agent.cfg.agent.self_review:
            from .agent import Scene
            from .memory.style import Style
            scene = Scene({"incoming": [{"who": title}], "group": True, "history": prompt["recent"][-10:],
                           "looked_up": [{"tool": "finding", "found": prompt["finding"]}] if prompt["finding"] else []},
                          Style(), turn, ("life", "self"), False)
            lines = await agent.review(scene, lines, 3, lenient=True)
        if not lines:
            store.trace(turn, ("life", "self"), "turn_end", {"status": "complete", "action": "join",
                                                             "summary": "想了想没说"})
            self._note(f"参与「{title}」", "想了想没说")
            return
        store.trace(turn, ("life", "self"), "turn_end", {"status": "complete", "action": "join",
                                                         "summary": f"在「{title}」说：{' / '.join(lines)}"})
        target = {"chat": key[1], "title": title}
        await self._send(target, lines, str(data.get("why", ""))[:120], f"主人让我参与「{title}」", prompt)

    async def _send(self, target: dict, lines: list[str], why: str, reason: str, prompt: dict,
                    *, background: bool = False):
        hub, store = self.hub, self.hub.agent.store
        key = ("wechat", target["chat"])
        turn_id = uuid4().hex
        store.trace(turn_id, key, "turn_start", {"initiative": True, "reason": reason, "why": why})
        store.trace(turn_id, key, "decide_request", {"system": PROMPT, "prompt": json.dumps(prompt, ensure_ascii=False),
                                                     "model": getattr(hub.agent.llm, "name", "?")})
        stub = Message("wechat", target["chat"], "", target["chat"], target["title"], "",
                       is_group=target["chat"].endswith("@chatroom"), chat_title=target["title"])
        recent = store.recent(key, 25)
        lines = fresh_lines(lines, [m.text for m in recent if m.by_agent])
        sent = 0
        failure = None
        for i, line in enumerate(lines):
            if i:
                await asyncio.sleep(min(1.5, 0.5 + len(line) / 20))
            actor = hub.sessions.get(key)
            replying = bool(actor and actor.driver and not actor.driver.done())
            if (store.muted(key) or store.owner_paused_until(key) or key in hub.mind.queue or replying
                    or (background and (hub.life.resting or hub.mind.queue))):
                break
            try:
                await hub.deliver(stub, line)
            except Exception as error:
                failure = error.code if isinstance(error, DeliveryError) else "error"
                code = error.code if isinstance(error, DeliveryError) else ""
                chunks = error.sent if isinstance(error, DeliveryError) else 0
                store.fail_turn(turn_id, key, error, sent=sent, action="initiate",
                                code=code, draft=line, sent_chunks=chunks)
                store.turn(key, "", "initiate", failure, hub.is_preview("wechat", key[1]),
                           cue=str(error), turn_id=turn_id)
                self._note(reason, "发送中断", to=target["title"], error=str(error)[:300], turn_id=turn_id)
                log.warning("initiative: send failed: %s", error)
                break
            sent += 1
            store.trace(turn_id, key, "delivery", {"index": i, "text": line,
                                                   "outcome": "preview" if hub.is_preview("wechat", key[1]) else "sent"})
        if not sent:
            if not failure:
                store.trace(turn_id, key, "turn_end", {"status": "silent", "action": "initiate"})
            return
        lines = lines[:sent]
        if not failure:
            store.turn(key, "", "initiate", "preview" if hub.is_preview("wechat", key[1]) else "sent", hub.is_preview("wechat", key[1]),
                       strength=5, tone="neutral", cue=why, turn_id=turn_id)
            store.trace(turn_id, key, "turn_end", {"status": "complete", "action": "initiate", "sent": sent})
        self.sent.append((time.time(), target["chat"]))
        self._note(reason, "发了", to=target["title"], why=why, lines=lines, turn_id=turn_id)
        log.info("initiative: messaged %s (%s): %s", target["title"], why, " / ".join(lines))
