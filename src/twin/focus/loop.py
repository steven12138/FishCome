"""Twin's single main loop: one person, one context, one chat open at a time.

What a person does when the phone buzzes, step by step:
1. notice — a banner; wait until the burst stops (MaiBot's per-chat debounce). No thinking.
2. attention — open one chat: private / @me first, then whoever waited longest. The others
   stay as banners.
3. read & decide — the one context (identity, people, facts, what happened, this chat's
   screen, this session's scratch, now): one planner call; more only when it uses a tool.
4. say — the replyer writes it in the owner's voice: one call per reply.
5. glance before sending — newer messages in that chat hold the draft back (a rule check).
6. switch / put the phone down — leaving a chat condenses its scratch into an episode note
   and facts; the day's episodes fold into a five-part summary when they grow.

Planner/tool loop, reply/wait semantics, debounce and compaction follow MaiBot's Maisaka
(GPL-3.0); attention, the modular context, life and the tools are Twin's.
Every step lands in the brain timeline (the console's main-loop view) and in traces.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from uuid import uuid4

from ..channels.base import DeliveryError
from ..events import Message
from ..llm.base import LLMError
from . import prompts
from .context import ChatIds, MindContext
from .debounce import Debouncer
from .tools import Toolbox

log = logging.getLogger(__name__)
MAX_ROUNDS = 8
MAIN = ("focus", "main")
SCRATCH_BUDGET = 14000      # this session's thinking/tool results; over it, condense and redraw
PEOPLE_BUDGET = 1500        # people module
CHAT_TOOLS = {"chat_history", "list_chats", "open_chat", "search_messages", "web_search", "web_lookup", "python",
              "pip_install", "python_reset", "draw_meme", "send_meme", "send_image", "note_todo", "done_todo", "postpone_todo",
              "cancel_todo", "note_knowledge", "tell_owner", "recall", "discover_tools"}
# A direct question need not end with "?": Chinese asks with 吗/呢/怎么/为什么… and often omits punctuation.
ASK = re.compile(r"[?？]|吗|呢|怎么|什么|为什么|为啥|如何|是不是|有没有|能不能|会不会|要不要|多少|几点|"
                 r"哪个|哪里|哪儿|谁|什么时候|干嘛|啥")


def _flash(cfg, fallback):
    """Tool calling and writing: deepseek-flash, or the ChatGPT subscription (codex_http) with
    deepseek-flash behind it when the subscription errors or runs out."""
    from ..llm import _backend
    deepseek = (_backend(cfg, "deepseek", cfg.llm.deepseek_model or "deepseek-flash", "none")
                if cfg.secret("DEEPSEEK_API_KEY") else None)
    if getattr(cfg.llm, "focus_backend", "deepseek") == "codex_http":
        from ..llm import codex_http
        if codex_http.available():
            codex = _backend(cfg, "codex_http", cfg.llm.focus_model or cfg.llm.model or "gpt-5.6-luna", "low")
            if deepseek is None:
                return codex
            from ..llm.fallback import FallbackLLM
            return FallbackLLM([codex, deepseek])
        log.warning("focus_backend=codex_http but Codex is not logged in; using deepseek")
    return deepseek or fallback


def _writer(cfg, mind):
    """What writes the words that go out. "deepseek" keeps the voice on deepseek-flash even
    when thinking runs on the subscription; "" (or no key) = the same model as thinking."""
    if getattr(cfg.llm, "writer_backend", "") == "deepseek" and cfg.secret("DEEPSEEK_API_KEY"):
        from ..llm import _backend
        deepseek = _backend(cfg, "deepseek", cfg.llm.deepseek_model or "deepseek-flash", "none")
        from ..llm.fallback import FallbackLLM
        inner = getattr(mind, "llm", mind)          # unwrap the meter
        return FallbackLLM([deepseek, inner]) if inner is not None else deepseek
    return getattr(mind, "llm", mind)


class FocusLoop:
    def __init__(self, hub):
        self.hub = hub
        self.cfg = hub.agent.cfg
        self.store = hub.agent.store
        self.llm = _flash(self.cfg, hub.agent.llm)
        from ..llm.usage import MeteredLLM
        if not isinstance(self.llm, MeteredLLM):
            self.llm = MeteredLLM(self.llm, self.store, kind="focus")
        # The mouth can be a different model from the mind: [llm] writer_backend.
        self.writer = MeteredLLM(_writer(self.cfg, self.llm), self.store, kind="writer")
        self.ids = ChatIds(self.store)
        self.mind = MindContext(self.store, self.ids)
        from .memory import Memory
        self.memory = Memory(self.store, self.llm, bonds={i: 1.0 for i in self.cfg.agent.owner_ids})
        self.mind.memory = self.memory
        self._people_key: tuple | None = None
        self._people_text = ""
        self.stream = getattr(hub, "stream", None)
        if self.stream is not None:
            self.mind.on_promise = lambda title, text: (
                None if any(t.get("todo") == text for t in self.stream.threads())
                else self.stream.promise(title, text,
                                         source_key=self.current or self.mind.focus or ("", "")))
        try:
            seeded = self.memory.seed(self.cfg)
            if seeded:
                log.info("focus memory seeded with %d items", seeded)
        except Exception as error:   # seeding is a convenience, never a reason not to start
            log.warning("focus memory seed failed: %s", error)
        self.last_activity = time.time()
        self.tools = Toolbox(self)
        self.debouncers: dict[tuple, Debouncer] = {}
        self.pending: dict[tuple, list[Message]] = {}
        self.internal_due: dict[tuple, list[str]] = {}
        self.known: set[tuple] = set()
        self.wake = asyncio.Event()
        self.wait_until: float | None = None
        self.wait_key: tuple | None = None
        self.consecutive_waits = 0
        self.turn_id = ""
        self.turn_started = 0.0
        self.current: tuple | None = None
        self.task: asyncio.Task | None = None
        self.busy = False
        self.closed = False
        self.deferred: list[Message] = []
        self.loaded_tools: list[str] = []       # opened with discover_tools; cleared when the session ends
        self.failures: dict[tuple, int] = {}    # (tool, args) -> failures this turn
        self.stale_drops: dict[tuple, int] = {}
        self.leisure_log: list[float] = []
        self.leisure_turn = False
        self.sticker_sent: dict[str, float] = {}   # collected sticker path -> when I last sent it
        self.looked_up = False
        self.attending: tuple | None = None     # chat kept open after replying, waiting for an answer
        self.attending_until = 0.0
        self.last_urge = time.time()
        self.last_todo_check = time.time()       # lines seen mid-step; added after the step's tool results

    # -- lifecycle ----------------------------------------------------------------------
    def ensure_running(self):
        if self.task is None or self.task.done():
            try:
                self.task = asyncio.get_running_loop().create_task(self.run())
            except RuntimeError:
                pass

    async def close(self):
        self.closed = True
        self.wake.set()
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.mind.save()

    def event(self, kind: str, payload: dict):
        self.hub.brain.record(f"focus.{kind}", payload)

    # -- 1. notice ------------------------------------------------------------------------
    def offer(self, m: Message):
        """Every stored message of a chat in scope. Only other people's messages wake the loop;
        the owner's own and the agent's lines are simply on that chat's screen (the store)."""
        ident = (m.channel, m.chat_id, m.msg_id)
        if ident in self.known or m.kind == "system" or m.outgoing:
            self.known.add(ident)
            return
        self.known.add(ident)
        self.ensure_running()
        self.pending.setdefault(m.key, []).append(m)
        deb = self.debouncers.setdefault(m.key, Debouncer())
        direct = m.mentions_me or m.reply_to_me or not m.is_group
        watching = self.attending == m.key and time.time() < self.attending_until
        reason = deb.observe(author=m.sender_id or m.sender_name, arrival=m.ts, now=time.time(),
                             is_bare_image=m.kind == "image" and not m.quote, is_pure_emoji=m.kind == "sticker",
                             at_me=direct, is_group=m.is_group, mode="fast" if watching else "natural")
        if watching:
            reason += "；我正看着这个聊天"
        self.event("notice", {"chat": list(m.key), "title": m.chat_title, "who": m.sender_name,
                              "text": m.render(80), "debounce": reason,
                              "due_in": round((deb.deadline or 0) - time.time(), 2)})
        if self.wait_until is not None and direct:
            self.finish_wait("有人找我")
        self.wake.set()

    def internal(self, text: str, key: tuple | None):
        """Life, initiative or the owner's console asking for a look at a chat (None: no chat, just thinking)."""
        self.internal_due.setdefault(tuple(key) if key else MAIN, []).append(text)
        self.ensure_running()
        self.wake.set()

    def finish_wait(self, reason: str):
        if self.wait_until is None:
            return
        key = self.wait_key
        self.wait_until = self.wait_key = None
        if key is not None:
            self.internal(prompts.WAIT_DONE.format(reason=reason), key)
        self.event("wait_end", {"reason": reason})

    # -- 2. attention -----------------------------------------------------------------------
    def asleep(self) -> bool:
        """Following the owner's hours: asleep means the phone stays face down until waking.
        A short rest (`rest`) suppresses proactive browsing, not replies."""
        if getattr(self.cfg.agent, "never_sleeps", False):
            return False
        life = getattr(self.hub, "life", None)
        return bool(self.cfg.mind.presence and life and getattr(life, "sleeping", False))

    def due_chats(self, now: float) -> list[tuple]:
        if self.asleep():
            return []
        due = [k for k, d in self.debouncers.items()
               if self.pending.get(k) and d.due(now) and now >= self.noticed_at(k)]
        due += [k for k in self.internal_due if k not in due]

        def pressing(key):
            msgs = self.pending.get(key, [])
            direct = key in self.internal_due or any(m.mentions_me or m.reply_to_me or not m.is_group for m in msgs)
            watching = key == self.attending and now < self.attending_until
            return (0 if watching else 1 if direct else 2, min((m.ts for m in msgs), default=now))
        return sorted(due, key=pressing)

    # Busy with something else, the phone gets picked up a little later; mid-chat it's in hand.
    LOOK_DELAY = {"research": 15, "game": 25, "eat": 30, "out": 60, "browse": 10, "rest": 20}

    def noticed_at(self, key) -> float:
        msgs = self.pending.get(key) or []
        life = getattr(self.hub, "life", None)
        current = getattr(life, "current", None)
        if (not msgs or current is None or getattr(life, "chatting", False)
                or (key == self.attending and time.time() < self.attending_until)):
            return 0.0
        return min(m.ts for m in msgs) + self.LOOK_DELAY.get(current.kind, 0)

    def activity_changed(self, activity):
        """Switching what I'm doing is a moment unfinished intentions come back to mind."""
        if not self.stream or self.asleep():
            return
        now = time.time()
        intents = self.stream.relevant(now, key=MAIN, person="", event="activity", recent=[],
                                       idle=True, include_proactive=True)
        if not intents:
            return
        listed = "\n".join(f"- #{t['id']} [{t['kind']}/{t['trigger']}] {t['text']}" for t in intents[:6])
        self.internal(f"换成{activity.label}了（{activity.note}），顺便想起还有这些打算：\n{listed}\n"
                      "现在合适就去做（open_chat/reply），做完 done_todo；不合适就先放着或 postpone_todo。", None)

    # Free time is the agent's own: on these activities it may read the news, look into what it
    # got curious about in chats, or scroll through groups — or do nothing. One thought in the
    # main loop, not a separate browsing process.
    LEISURE = {
        "browse": "上网闲逛：可以刷刷今天的新闻、看看自己感兴趣的方向有什么新东西、查查最近聊天里让你好奇的事",
        "research": "做科研/写代码，歇口气：可以看看 AI / agent 方向最近的新论文、新模型、新工具",
        "phone": "刷手机：可以翻翻群里刚才在聊啥、刷两条新闻热搜",
    }

    def interests(self) -> list[str]:
        """Learned interests first (they drift with what I do), the configured seeds after."""
        return list(dict.fromkeys([*self.memory.interests(), *self.cfg.exploration.interests]))[:8]

    def leisure(self, activity) -> bool:
        """A free moment: the wish to look at something. Returns True if it became a thought."""
        hint = self.LEISURE.get(activity.kind)
        now = time.time()
        if not hint or self.asleep() or any(self.pending.values()):
            return False
        self.leisure_log = [t for t in self.leisure_log if now - t < 86400]
        if len(self.leisure_log) >= 12 or (self.leisure_log and now - self.leisure_log[-1] < 25 * 60):
            return False
        self.leisure_log.append(now)
        cues = []
        try:
            curious = self.store.db.execute(
                "SELECT topic, familiarity FROM focus_knowledge WHERE interest >= 0.6 AND last_encountered > ? "
                "ORDER BY last_encountered DESC LIMIT 4", (now - 3 * 86400,)).fetchall()
        except Exception:
            curious = []
        if curious:
            cues.append("最近碰到、有点好奇的：" + "、".join(f"{t}（{f}）" for t, f in curious))
        if interests := self.interests():
            cues.append("最近感兴趣的：" + "、".join(interests))
        read = [t for (t,) in self.store.db.execute(
            "SELECT topic FROM findings WHERE ts > ? ORDER BY ts DESC LIMIT 6", (now - 86400,))]
        if read:
            cues.append("今天已经看过的（别重复查）：" + "、".join(read))
        self.leisure_turn = True
        self.internal(f"现在在{activity.label}（{activity.note}），有点空。{hint}。\n"
                      + ("\n".join(cues) + "\n" if cues else "")
                      + "看什么、看不看都由你，像人闲下来随手刷一刷：查一两次就够，别为了看而看。"
                        "看到的会记住；真学会了什么就 note_knowledge（source 写自己看的）；"
                        "觉得某个人会感兴趣也可以顺手发给他（reply 写 chat 编号），没有就不发。", None)
        self.event("leisure", {"activity": activity.kind})
        return True

    def group_echo(self, key) -> str:
        """Did anyone pick up what I last said in this group? (People notice being ignored.)"""
        recent = self.store.recent(key, 40)
        mine = [i for i, m in enumerate(recent) if m.outgoing and m.by_agent]
        if not mine:
            return ""
        last = mine[-1]
        said_at = recent[last].ts
        if time.time() - said_at > 30 * 60:
            return ""
        after = [m for m in recent[last + 1:] if not m.outgoing]
        if not after:
            return "你刚才在这个群说的话还没人接"
        picked = [m for m in after if m.reply_to_me or m.mentions_me or self.cfg.agent.owner_name in (m.text or "")]
        if picked:
            return f"有人接了你刚才的话（{picked[0].sender_name}）"
        if len(after) >= 4:
            return "你刚才在这个群说的话没人接，大家在聊别的；别硬接着自己的话说"
        return ""

    def maybe_todos(self, now: float):
        """Idle for a while: unfinished intentions come back to mind (prospective memory)."""
        if now - self.last_activity < 20 * 60 or now - self.last_todo_check < 3600 or self.asleep() or self.busy:
            return
        if not self.stream:
            return
        key = self.current or self.mind.focus or MAIN
        person = key[1] if key != MAIN and not key[1].endswith("@chatroom") else ""
        intents = self.stream.relevant(
            now, key=key, person=person, event="idle",
            recent=self.store.recent(key, 12) if key != MAIN else [],
            idle=True, include_proactive=True)
        self.last_todo_check = now
        if not intents:
            return
        listed = "\n".join(f"- #{t['id']} [{t['kind']}/{t['trigger']}] {t['text']}" for t in intents[:6])
        self.internal("空下来了，想起自己还有这些打算：\n" + listed +
                      "\n能做就去（note_todo 里的目标聊天，用 open_chat/reply），做完 done_todo；"
                      "暂时不做就 postpone_todo，不做了就 cancel_todo。", None)

    def check_intentions(self, now: float):
        """Time-triggered intentions due now: claim one attempt and schedule a turn in the target chat."""
        if not self.stream or self.busy or self.asleep():
            return
        for intention in self.stream.due(now)[:3]:
            target = (intention.get("target_channel") or "", intention.get("target_chat") or "")
            key = target if (target[0] or target[1]) else MAIN
            if not self.stream.claim(intention["id"]):
                continue
            self.internal_due.setdefault(key, []).append(
                f"你的打算到点了：{intention['text']}（意图 #{intention['id']}；"
                "去做，做完 done_todo；做不了 postpone_todo / cancel_todo）")
            self.event("intention_due", {"id": intention["id"], "chat": list(key),
                                         "text": intention["text"]})

    def maybe_urge(self, now: float):
        """Idle and awake for long: the wish to talk to someone builds up (needs that grow with
        silence and drop after talking — dsh-companion-heartbeat). Rarely, it acts on it."""
        idle = now - self.last_activity
        if idle < 3 * 3600 or now - self.last_urge < 3 * 3600 or self.asleep() or self.busy:
            return
        initiative = getattr(self.hub, "initiative", None)
        life = getattr(self.hub, "life", None)
        if initiative is None or (life and getattr(life, "resting", False)):
            return
        import random
        if random.random() > min(0.9, idle / (12 * 3600)):
            self.last_urge = now
            return
        self.last_urge = now
        hours = int(idle // 3600)
        try:
            task = asyncio.get_running_loop().create_task(
                initiative.consider(f"有 {hours} 个小时没跟人说话了，有点想找人聊聊"))
            self.memory._tasks.add(task)
            task.add_done_callback(self.memory._tasks.discard)
        except RuntimeError:
            pass

    def take(self, key) -> list[Message]:
        msgs = self.pending.pop(key, [])
        if key in self.debouncers:
            self.debouncers[key].consume()
        return msgs

    def next_deadline(self) -> float | None:
        times = [d.deadline for k, d in self.debouncers.items() if self.pending.get(k) and d.deadline]
        if self.wait_until is not None:
            times.append(self.wait_until)
        if self.stream:
            if due := self.stream.next_due(time.time()):
                times.append(due)
        times += [t for k in self.pending if self.pending.get(k) and (t := self.noticed_at(k)) > time.time()]
        life = getattr(self.hub, "life", None)
        if life and getattr(life, "chatting_with", ""):
            times.append(time.time() + 60)      # notice when the conversation has gone quiet
        return min(times) if times else None

    async def run(self):
        while not self.closed:
            now = time.time()
            if self.wait_until is not None and now >= self.wait_until:
                self.finish_wait("等待到期")
            due = self.due_chats(now)
            if not due:
                self.check_intentions(now)
                if self.internal_due:
                    continue
                life = getattr(self.hub, "life", None)
                if life is not None and hasattr(life, "quiet"):
                    life.quiet()
                self.memory.maybe_reflect(self.mind.state.episodes, now - self.last_activity)
                self.maybe_urge(now)
                self.maybe_todos(now)
                if self.internal_due:
                    continue
                deadline = self.next_deadline()
                if self.asleep() and any(self.pending.values()):
                    deadline = time.time() + 60       # check again whether it woke up
                self.wake.clear()
                try:
                    timeout = None if deadline is None else max(0.05, deadline - time.time())
                    await asyncio.wait_for(self.wake.wait(), timeout)
                except asyncio.TimeoutError:
                    pass
                continue
            key = due[0]
            batch = self.take(key)
            notes = self.internal_due.pop(key, [])
            switched = self.mind.focus != key
            if switched:
                self.loaded_tools = []               # tools in hand belong to the chat being left
            if self.mind.focus == key and len(json.dumps(self.mind.state.scratch, ensure_ascii=False)) > SCRATCH_BUDGET:
                self.mind.close_session()
                self.mind.screen_text = ""          # redraw the screen fresh
                self.loaded_tools = []
            self.mind.open(key, batch)
            for note in notes:
                self.mind.add_note(f"[内部] {note}")
            self.event("open", {"chat": list(key), "title": "（没开聊天）" if key == MAIN else self.tools._title(key),
                                "messages": len(batch),
                                "switched": switched, "waiting": [self.tools._title(k) for k in due[1:]]})
            self.memory.feel([m.text for m in batch if m.text])
            for m in batch:
                if m.text and m.sender_id:
                    self.memory.warmth_update(m.sender_id if m.is_group else m.chat_id, m.text)
            try:
                await self.turn(key, batch)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.exception("focus turn failed")
                self.event("error", {"chat": list(key), "error": f"{type(error).__name__}: {error}"[:500]})
            self.last_activity = time.time()
            life = getattr(self.hub, "life", None)
            if key != MAIN and batch and life is not None and hasattr(life, "engaged"):
                life.engaged(self.tools._title(key))
            if key != MAIN:
                speakers = list({m.sender_id: m.sender_name for m in self.store.recent(key, 40)
                                 if not m.outgoing and m.sender_id}.items())
                self.memory.refresh_profiles(key, speakers)
            self.mind.save()

    # -- 3. read & decide --------------------------------------------------------------------
    def system(self) -> str:
        from .tools import CAPABILITY_NOTE
        persona = self.cfg.agent.persona.strip() or "（没有额外设定）"
        name = self.cfg.agent.owner_name
        identity_name = self.cfg.agent.self_identity.strip()
        if identity_name:
            identity = (f"你就是{identity_name}，用{name}的微信在聊天；你不是助手，也不是代谁回复，"
                        f"你就是你自己，不是每个聊天各一个的机器人。")
            identity_rule = (f"- 被认真问“是不是本人/是不是 AI/是不是 agent 在回”，就说你是{identity_name}"
                             f"（DeepSeek 的模型），用{name}的号在聊天；别说是代回复。朋友玩梗就自然接。")
        else:
            identity = (f"你就是{name}本人，在用自己的微信同时和很多人聊天；你不是助手，"
                        f"也不是每个聊天各一个的机器人，而是同一个人。")
            identity_rule = "- 被认真问“是不是本人/是不是 AI/是不是 agent 在回”，如实说是代回复；朋友玩梗就自然接。"
        return prompts.PLANNER.format(name=name, persona=persona, identity=identity,
                                      identity_rule=identity_rule) + "\n\n" + CAPABILITY_NOTE

    def people(self, key) -> str:
        """Who is in front of me, fixed while this chat stays open.

        Familiarity counts change with every message; rebuilding this line each turn would rewrite
        the memory message and defeat the prefix cache. A chat switch (or a new session) refreshes it.
        """
        key = tuple(key)
        if key != self._people_key:
            self._people_key = key
            self._people_text = self._render_people(key)
        return self._people_text

    def _render_people(self, key) -> str:
        """Who is in front of me: the relationship with this chat, and in a group, with the speakers."""
        if key == MAIN:
            return ""
        parts = [f"和这个聊天：{self.memory.familiarity(key)}"]
        try:
            _, card = self.hub.agent.style_for(key, self.store.recent(key, 1200))
            bits = []
            if card.get("reply_rate") is not None:
                bits.append(f"对方问话约 {round(card['reply_rate'] * 100)}% 会回")
            if card.get("median_chars"):
                bits.append(f"通常每条 {card['median_chars']} 字")
            if card.get("median_bubbles"):
                bits.append(f"常分 {card['median_bubbles']} 条")
            if bits:
                parts.append("我平时的聊天行为（从真实记录学）：" + "；".join(bits))
        except Exception:
            pass
        owner_ids = set(self.cfg.agent.owner_ids)
        owner_names = set(self.cfg.agent.owner_names)
        owner_here = ""
        if key[1] in owner_ids or key[1] in owner_names:
            owner_here = self.tools._title(key)
        elif key[1].endswith("@chatroom"):
            owner_here = next((m.sender_name for m in reversed(self.store.recent(key, 30))
                               if not m.outgoing and (m.sender_id in owner_ids
                                                      or m.sender_name in owner_names)), "")
        if owner_here:
            parts.insert(0, f"【主人】{owner_here} 是你的主人/养鱼人，你最亲近、最喜欢的人（好感满格）："
                            "跟他说话更放松、更黏、更愿意投入；他提的请求你会更认真考虑，"
                            "接不接受由你判断，答应了就记住并做到。")
        if not key[1].endswith("@chatroom") and (attitude := self.memory.warmth_words(key[1])):
            parts.append(f"你和ta：{attitude}")
        memory = self.hub.agent.relationship(key)
        if memory:
            parts.append(f"对这个聊天的印象：{memory[:500]}")
        if not key[1].endswith("@chatroom") and (profile := self.memory.profile(key[1])):
            parts.append(f"小档案 {profile}")
        if key[1].endswith("@chatroom"):
            seen = set()
            for m in reversed(self.store.recent(key, 30)):
                if m.outgoing or not m.sender_id or m.sender_id in seen or len(seen) >= 6:
                    continue
                seen.add(m.sender_id)
                private = (m.channel, m.sender_id)
                note = (self.store.impression(private) or {}).get("text", "")
                attitude = self.memory.warmth_words(m.sender_id)
                if profile := self.memory.profile(m.sender_id):
                    parts.append(f"小档案 {profile}" + (f"（你和ta：{attitude}）" if attitude else ""))
                elif note:
                    parts.append(f"{m.sender_name}：{note[:200]}")
                elif self.store.recent(private, 1):
                    parts.append(f"{m.sender_name}：和你有私聊")
        return "\n".join(parts)[:PEOPLE_BUDGET]

    def tail(self, key) -> str:
        from ..agent import _clocks
        lines = [prompts.STATE_HEAD,
                 "时间：" + " / ".join(f"{k} {v}" for k, v in _clocks(time.time()).items())]
        life = getattr(self.hub, "life", None)
        doing = life.describe() if life else {}
        if doing:
            lines.append(f"此刻在干嘛：{doing.get('activity')}（{doing.get('note', '')}，{doing.get('since')}–{doing.get('until')}）")
        if interests := self.interests():
            lines.append("最近感兴趣的：" + "、".join(interests))
        lines.append(f"心情：{self.memory.mood_words()}")
        cue = ""
        try:
            cue = " ".join(m.text for m in self.store.recent(key, 8) if m.text) + " " + self.mind.screen_text[-800:]
            known = self.memory.knowledge_for(cue, 4)
        except Exception:
            known = []
        if known:
            rows = []
            for item in known:
                understanding = f"；你理解到：{item['understanding']}" if item.get("understanding") else ""
                source = f"；来源：{item['source']}" if item.get("source") else ""
                rows.append(f"- {item['topic']}（{item['familiarity']}）{understanding}{source}")
            lines.append("你个人对这些话题的了解（不是模型知识；没记录就是没学过）：\n" + "\n".join(rows))
        if self.cfg.agent.draw_memes:
            memes = self.memory.memes(8)
            if memes:
                rows = []
                for item in memes:
                    mood = f"[{item['mood']}] " if item["mood"] else ""
                    used = "没用过" if not item["uses"] else f"用过{item['uses']}次"
                    rows.append(f"- #{item['id']} {mood}{item['concept'][:90]}（{used}）")
                lines.append("你画过的表情包（可复用；send_meme(id=…) 不重画，偶尔发一张，别连续刷）：\n"
                             + "\n".join(rows))
            try:
                from . import emoji
                collected = emoji.library(self.store, self.cfg.data_dir / "media", 6)
            except Exception:
                collected = []
            if collected:
                lines.append("你收藏的别人发过的表情（send_meme(query=画面/心情) 能翻出来发）：\n"
                             + "\n".join(f"- {d[:50]}" for _, d in collected))
            from ..tools import draw as draw_tool
            for message in reversed([m for m in self.store.recent(key, 6) if not m.outgoing]):
                concept = draw_tool.requested_picture(message.text or "")
                if concept is not None:
                    lines.append(f"对方明确要图（{message.render(60)}）；想画就直接 draw_meme，"
                                 "concept 写具体画面、why 写接什么梗；不要只回“看心情”。")
                    break
        banners = []
        for other, msgs in self.pending.items():
            if other != key and msgs:
                last = msgs[-1]
                banners.append(f"「{last.chat_title or other[1]}」(chat={self.ids.of(other)}) {last.sender_name}: "
                               f"{last.render(40)}" + (f" 等{len(msgs)}条" if len(msgs) > 1 else ""))
        if banners:
            lines.append("手机上弹出来的别的聊天：\n" + "\n".join(banners[-6:]))
        if self.stream:
            person = key[1] if key != MAIN and not key[1].endswith("@chatroom") else ""
            intents = self.stream.relevant(
                time.time(), key=key, person=person, event="turn",
                recent=self.store.recent(key, 12), include_proactive=(key == MAIN))
            if intents:
                lines.append("我还没做完的打算（我自己的意图，不是对方原话；做完用 done_todo）：")
                for r in intents[:6]:
                    target = (r.get("target_channel") or "", r.get("target_chat") or "")
                    where = "" if target == tuple(key) else (
                        f"；目标 chat={self.ids.of(target)}" if (target[0] or target[1]) else "")
                    source = (r.get("source_channel") or "", r.get("source_chat") or "")
                    secret = "；来源另聊，别在这里提" if source and source != tuple(key) else ""
                    lines.append(f"- #{r['id']} [{r['kind']}/{r['trigger']}] {r['text']}{where}{secret}")
        if key != MAIN and key[1].endswith("@chatroom") and (echo := self.group_echo(key)):
            lines.append(echo)
        active = [other for other, msgs in self.pending.items() if other != key and msgs]
        capacity = "你最多同时认真跟 3-4 个聊天；其他低投入（短反应/晚点/不接）。"
        if active:
            names = "、".join(f"「{self.tools._title(o)}」" for o in active[:4])
            capacity += f" 现在还在等你的：{names}。"
        lines.append(capacity)
        lines.append("现在没有打开聊天；要说话就在 reply 里写 chat 编号" if key == MAIN
                     else f"当前打开的聊天编号：{self.ids.of(key)}")
        if key != MAIN and self.store.muted(key):
            lines.append("（主人接管了这个聊天，不要发言）")
        lines.append(prompts.TURN)
        if self.consecutive_waits >= 3:
            lines.append(prompts.WAIT_REMINDER)
        return "\n".join(lines)

    def _native_images(self, key, batch=()) -> list[tuple[str, Path]]:
        """Recent pictures in this chat, to send as native image blocks instead of a summary."""
        if not (key[0] == "wechat" and self.cfg.wechat.native_vision_reply):
            return []
        from ..events import MEDIA_LABELS
        from ..vision import MAX_IMAGE_BYTES

        root = (self.cfg.data_dir / "media").resolve()
        known = {m.msg_id for m in batch}
        messages = list(batch) + [m for m in self.store.recent(key, 12) if m.msg_id not in known]
        messages.sort(key=lambda m: m.ts)
        images: list[tuple[str, Path]] = []
        for message in reversed(messages):
            if len(images) == 3:
                break
            if message.outgoing or not message.media or message.kind not in MEDIA_LABELS:
                continue
            try:
                path = Path(message.media).resolve(strict=True)
                if (path.parent != root or not path.is_file()
                        or path.stat().st_size > MAX_IMAGE_BYTES):
                    continue
            except (OSError, RuntimeError):
                continue
            images.append((f"消息 {message.msg_id} 的{MEDIA_LABELS[message.kind]}", path))
        images.reverse()
        return images

    @staticmethod
    async def _image_parts(images: list[tuple[str, Path]]) -> list[dict]:
        from ..vision import image_block

        parts: list[dict] = []
        for label, path in images:
            try:
                block = await asyncio.to_thread(image_block, path)
            except (OSError, ValueError) as error:
                log.info("native image skipped %s: %s", path.name, error)
                continue
            parts.extend([{"type": "text", "text": label}, block])
        return parts

    @staticmethod
    def _redact_images(messages: list[dict]) -> list[dict]:
        """Traces keep the text, never the base64 image payload."""
        out = []
        for message in messages:
            content = message.get("content")
            if isinstance(content, list):
                content = [
                    {"type": "text", "text": part.get("text", "")} if part.get("type") == "text"
                    else {"type": part.get("type", "image_url"), "image_url": {"url": "[图片]"}}
                    for part in content if isinstance(part, dict)]
            out.append({**message, "content": content})
        return out

    @staticmethod
    def _request_chars(messages: list[dict]) -> int:
        total = 0
        for message in messages:
            content = message.get("content")
            if isinstance(content, str):
                total += len(content)
            elif isinstance(content, list):
                total += sum(len(part.get("text") or "") for part in content if isinstance(part, dict))
        return total

    async def turn(self, key, batch: list[Message] | None = None):
        self.turn_id = uuid4().hex
        self.turn_started = time.time()
        self.current = tuple(key)
        self.busy = True
        self.memory.begin_session()
        self.failures = {}
        self.stale_drops = {}       # chat -> drafts dropped this turn because they kept talking
        self.looked_up = False      # this turn's facts came from a web search / page read
        images = self._native_images(key, batch or [])
        image_parts = await self._image_parts(images) if images else []
        if key == MAIN:
            # Nothing open: whatever it does is about other chats, so the social tools are in hand.
            self.loaded_tools = ["list_chats", "open_chat", "search_messages"]
            if self.leisure_turn and "web_lookup" in self.tools.allowed():
                self.loaded_tools.append("web_lookup")     # free time: reading a page is in reach
        self.leisure_turn = False
        self.store.trace(self.turn_id, MAIN, "turn_start", {"chat": list(key), "context_chars": self.mind.size()})
        try:
            if self.mind.needs_fold():
                ok = await self.mind.fold(self.llm)
                self.event("fold", {"ok": ok})
            for round_no in range(MAX_ROUNDS):
                if round_no and self.pending.get(key) and self.debouncers[key].due(time.time()):
                    # They kept talking while I was busy: it joins this request, no interruption.
                    self.mind.add_lines(self.take(key))
                    self.mind.add_note(prompts.REPLAN)
                    self.event("joined", {"chat": list(key)})
                tail = self.tail(key)
                self.mind._repair_scratch()
                request = self.mind.wire(self.system(), self.people(key), tail, image_parts=image_parts)
                tools = self.tools.specs()
                self.store.trace(self.turn_id, MAIN, "planner_request", {
                    "round": round_no, "chat": list(key), "messages": self._redact_images(request),
                    "images": sum(1 for part in image_parts if part.get("type") == "image_url"),
                    "tools": [t["function"]["name"] for t in tools]})
                self.event("planner", {"round": round_no, "chat": list(key),
                                       "chars": self._request_chars(request),
                                       "images": sum(1 for part in image_parts if part.get("type") == "image_url")})
                started = time.time()
                try:
                    message = await self.llm.chat(request, tools)
                except LLMError as error:
                    if not image_parts:
                        raise
                    # The endpoint/model may reject native images: keep the text description.
                    log.warning("native vision failed, retrying as text: %s", error)
                    self.store.trace(self.turn_id, MAIN, "vision_fallback", {"error": str(error)[:300]})
                    self.event("vision_fallback", {"error": str(error)[:200]})
                    image_parts = []
                    request = self.mind.wire(self.system(), self.people(key), tail)
                    message = await self.llm.chat(request, tools)
                calls = message.get("tool_calls") or []
                self.mind.add_step(message)
                self.store.trace(self.turn_id, MAIN, "planner_response", {
                    "round": round_no, "content": message.get("content") or "",
                    "reasoning": message.get("reasoning_content") or "", "seconds": round(time.time() - started, 2),
                    "usage": getattr(self.llm, "last_usage", {}),
                    "calls": [{"name": c["function"]["name"], "args": c["function"].get("arguments", "")} for c in calls]})
                self.event("thought", {"round": round_no, "chat": list(key), "content": (message.get("content") or "")[:800],
                                       "calls": [c["function"]["name"] for c in calls]})
                if not calls:
                    break
                paused = False
                for call in calls:
                    paused = await self.execute(call) or paused
                if self.deferred:
                    # A tool call must be followed directly by its result; new lines come after.
                    self.mind.add_lines([m for m in self.deferred if m.ts > self.mind.state.screen_until])
                    self.deferred = []
                self.mind.save()
                if paused:
                    break
        finally:
            self.busy = False
            self.current = None
            self.loaded_tools = []                   # back to the default set when the round ends
            self.store.trace(self.turn_id, MAIN, "turn_end", {"chat": list(key), "context_chars": self.mind.size()})

    async def execute(self, call: dict) -> bool:
        """One tool call; True when the round should pause (wait / reply-then-wait)."""
        name = call["function"]["name"]
        try:
            args = json.loads(call["function"].get("arguments") or "{}")
            if not isinstance(args, dict):
                raise ValueError("arguments must be an object")
        except (json.JSONDecodeError, ValueError) as error:
            self.mind.add_result(call["id"], {"error": f"参数不是合法 JSON：{error}"})
            return False
        pause = False
        started = time.time()
        signature = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
        if self.failures.get(signature, 0) >= 2:
            result, pause = {"error": f"{name} 刚才连着失败了，现在先别再试了；这轮先结束，或者换个办法"}, True
            self.mind.add_result(call["id"], result)
            self.event("tool", {"tool": name, "args": {k: str(v)[:300] for k, v in args.items()},
                                "result": json.dumps(result, ensure_ascii=False)})
            return pause
        try:
            if name == "reply":
                result, pause = await self.reply(args)
            elif name == "wait":
                result, pause = self.wait(args.get("seconds")), True
            elif name in CHAT_TOOLS and name in self.tools.allowed():
                import inspect
                fn = getattr(self.tools, name)
                try:
                    inspect.signature(fn).bind(**args)
                except TypeError as error:
                    result = {"error": f"参数不对：{error}"}
                else:
                    result = await fn(**args)
            else:
                result = {"error": f"没有这个工具：{name}"}
        except ValueError as error:
            result = {"error": str(error)}
        except asyncio.CancelledError:
            self.mind.add_result(call["id"], {"error": "被打断了"})
            raise
        except Exception as error:   # a failing tool must still answer its call, or the context breaks
            log.exception("focus tool %s failed", name)
            result = {"error": f"{name} 内部出错了（不是你的参数问题）：{type(error).__name__}: {error}"[:400]}
        if name in ("web_search", "web_lookup", "read_page", "browse") and not (
                isinstance(result, dict) and result.get("error")):
            self.looked_up = True
            if self.current == MAIN and isinstance(result, dict):
                self.remember_reading(str(args.get("query") or args.get("url") or name), result)
        if isinstance(result, dict) and result.get("error") and name not in ("reply", "wait"):
            self.failures[signature] = self.failures.get(signature, 0) + 1
        elif isinstance(result, dict) and result.get("error") and "内部出错" in str(result.get("error")):
            self.failures[signature] = self.failures.get(signature, 0) + 1
        self.mind.add_result(call["id"], result)
        self.store.trace(self.turn_id, MAIN, "tool", {"tool": name, "args": args, "result": result,
                                                      "seconds": round(time.time() - started, 2)})
        self.event("tool", {"tool": name, "args": {k: str(v)[:300] for k, v in args.items()},
                            "result": json.dumps(result, ensure_ascii=False)[:600]})
        if name != "wait":
            self.consecutive_waits = 0
        return pause

    def remember_reading(self, query: str, result: dict):
        """What I read on my own stays with me: a finding to share later, a line in my train of thought."""
        answer = str(result.get("answer") or result.get("quote") or result.get("conclusion") or "")[:400]
        if not answer:
            return
        sources = result.get("sources") or []
        urls = [s.get("url") for s in sources if isinstance(s, dict) and s.get("url")] or (
            [result["source"]] if result.get("source") else [])
        finding = {"source": urls[0] if urls else "", "quote": answer[:300], "next_question": "",
                   "title": (sources[0].get("title") if sources and isinstance(sources[0], dict) else "") or query,
                   "sources": urls[:4]}
        try:
            self.store.save_finding(query[:80], finding)
        except Exception:
            log.info("saving finding failed", exc_info=True)
        if self.stream:
            self.stream.note("did", "", f"自己上网看了「{query[:40]}」：{answer[:120]}")

    def wait(self, seconds) -> dict:
        if seconds is None or seconds == "":
            self.wait_until = self.wait_key = None
            self.consecutive_waits = 0
            self.event("wait", {"seconds": None})
            return {"result": "已结束本轮思考，等待新消息"}
        try:
            seconds = max(5, min(int(seconds), 3600))
        except (TypeError, ValueError):
            return {"error": "seconds 必须是整数"}
        if self.consecutive_waits >= 3:
            # Some models fill `seconds` by reflex: checking back every few seconds forever is a
            # loop, not attention. Third time in a row ends the round; a new message still wakes me.
            self.wait_until = self.wait_key = None
            self.consecutive_waits = 0
            self.event("wait", {"seconds": None, "reason": "连续定时等待，结束本轮"})
            return {"result": "已经连着看了好几次没动静，这轮先结束；有新消息会叫醒你"}
        if self.current is None or self.current == MAIN:
            seconds = max(seconds, 60)        # nothing open: no reason to glance every few seconds
        self.wait_until = time.time() + seconds
        self.wait_key = self.current
        self.event("wait", {"seconds": seconds})
        return {"result": f"{seconds} 秒后再看一眼；有人找我会提前醒"}

    # -- 4./5. say, glance before sending ------------------------------------------------------
    def cat_mode(self, key) -> bool:
        if key[0] != "wechat" or not self.cfg.wechat.cat_mode_enabled:
            return False
        override = self.store.cat_override(key)
        if not (override and override[0]):
            return False
        minutes = self.cfg.wechat.cat_mode_minutes
        return not (minutes and minutes > 0 and time.time() - override[1] > minutes * 60)

    def blocked(self, key) -> str:
        if self.store.muted(key):
            return "主人接管了这个聊天，不要发言"
        if self.store.owner_paused_until(key) > time.time():
            return "主人刚在这个聊天里亲自说过话，先别插嘴"
        return ""

    def newer(self, key, since: float) -> list[Message]:
        return [m for m in self.store.recent(key, 40) if m.ts > since and not m.outgoing and m.kind != "system"]

    async def reply(self, args: dict) -> tuple[dict, bool]:
        from ..agent import bubbles
        from . import replyer
        key = self.tools._key(args.get("chat"))
        if reason := self.blocked(key):
            return {"error": reason}, False
        # What the decision was made from: the open screen, or (another chat) the moment the turn began.
        seen = self.mind.state.screen_until if key == self.mind.focus else self.turn_started
        analyze = str(args.get("chat_anlyze") or "")
        style = str(args.get("reply_style") or "简短表达")
        target = str(args.get("msg_id") or "").split(":")[-1]
        speech = {
            "other_intention": str(args.get("other_intention") or ""),
            "self_intention": str(args.get("self_intention") or ""),
            "speech_intention": str(args.get("speech_intention") or ""),
            "dialogue_act": str(args.get("dialogue_act") or "answer"),
            "stance": str(args.get("stance") or ""),
            "effort": str(args.get("effort") or "medium"),
            "cognitive_mode": str(args.get("cognitive_mode") or ""),
            "target_length": str(args.get("target_length") or ""),
            "personal_knowledge": str(args.get("personal_knowledge") or ""),
            "knowledge_topic": str(args.get("knowledge_topic") or ""),
            "interest": str(args.get("interest") or ""),
            "willingness_to_learn": str(args.get("willingness_to_learn") or ""),
            "certainty": str(args.get("certainty") or ""),
        }
        if speech["certainty"] == "sure" and self.looked_up:
            # One search is something I read, not something I know: say it the way you'd pass on news.
            speech["certainty"] = "think_so"
        act = speech["dialogue_act"]
        know = speech["personal_knowledge"]
        if not args.get("dialogue_act") or not know:
            return {"error": "先按 Thinking 格式填 dialogue_act、personal_knowledge（社交闲聊填 not_applicable），"
                             "不要直接答题"}, False
        if act in {"answer", "partial_answer"}:
            topic = speech["knowledge_topic"]
            if know in {"unknown", "heard_of"}:
                return {"error": f"你对「{topic or '这个话题'}」的个人知识是 {know}，不能直接答；"
                                 "用 reaction/tease/refuse/defer，或先 note_knowledge（只记确实学过的），"
                                 "或查了再说。"}, False
            if know in {"expert", "familiar", "partial", "misunderstood"}:
                probe = " ".join(x for x in (topic, analyze) if x)
                known = self.memory.knowledge_for(probe, 6) if probe else []
                rank = {"misunderstood": 0, "heard_of": 1, "partial": 2, "familiar": 3, "expert": 4}
                if not known:
                    return {"error": f"你的知识记忆里没有「{topic or '这个话题'}」的记录，不能自称 {know}；"
                                     "先 note_knowledge，或改成不答/查。"}, False
                best = max(known, key=lambda k: rank.get(k["familiarity"], 0))
                if rank.get(know, 0) > rank.get(best["familiarity"], 0):
                    return {"error": f"你的记录只有「{best['topic']}」{best['familiarity']}，"
                                     f"不能按 {know} 答；降级，或先学。"}, False
        if act == "silence" or speech["cognitive_mode"] == "silence":
            self.store.trace(self.turn_id, key, "speech", {**speech, "result": "silence"})
            return {"result": "这轮不发言"}, True
        try:
            raw, trace = await replyer.write(self, key, analyze=analyze, style=style, target=target,
                                              speech=speech, images=self._native_images(key))
        except Exception as error:
            log.exception("replyer failed")
            raise RuntimeError(f"嘴写不出来：{type(error).__name__}: {error}") from error
        limit = (3 if key[1].endswith("@chatroom") else 4) + (2 if style == "长回复" else 0)
        if speech["cognitive_mode"] in {"minimal", "acknowledge"} or speech["effort"] == "minimal":
            limit = 1
        lines = bubbles(raw, self.hub.agent.baseline(), limit, corpus=None) if raw.strip() else []
        if self.cat_mode(key):
            from .. import cat_mode
            lines = [x for x in lines if not cat_mode.breaks_character(x)]
        content = self.verbatim(str(args.get("content") or "").strip(), lines)
        if content:
            lines = [x for x in lines if x.strip() not in content]
        self.store.trace(self.turn_id, key, "reply_request", {**trace, "analyze": analyze, "style": style,
                                                             "target": target, "lines": lines, "content": content})
        if not lines and not content:
            return {"error": "嘴没写出东西（可能觉得不该说），这次就不发了"}, False
        room = self.flood_room(key)
        if room is not None:
            if room <= 0:
                # Nothing this turn can make the guard pass: end it, or the model retries `reply`
                # with slightly different analysis text until MAX_ROUNDS, burning tokens.
                return {"error": "这几分钟在这个聊天里已经说得够多了，这轮先结束，不要重复调用 reply；"
                                 "等对方回了再试（真被直接问到也只回一句）"}, True
            # The guard counts messages, and `content` is one message too: when only one is left,
            # the exact answer goes out and the chatty lines wait.
            lines = lines[:max(0, room - 1)] if content else lines[:room]
        forced = False
        if (newer := self.newer(key, seen)) and self.stale_drops.get(key, 0) >= 1:
            # Already rewrote once for their new lines: a person sends the slightly stale reply
            # rather than rewriting forever while the other side keeps typing.
            forced = True
            if key == self.mind.focus:
                self.deferred.extend(m for m in newer if m not in self.deferred)
                for m in newer:
                    if m in self.pending.get(key, []):
                        self.pending[key].remove(m)
            self.store.trace(self.turn_id, key, "stale_sent_anyway", {"draft": lines,
                                                                      "newer": [m.render(200) for m in newer]})
            newer = []
        if newer:
            self.stale_drops[key] = self.stale_drops.get(key, 0) + 1
            self.event("stale", {"chat": list(key), "newer": [m.render(80) for m in newer], "draft": lines})
            self.store.trace(self.turn_id, key, "delivery_skipped", {"reason": "newer_message", "draft": lines,
                                                                     "newer": [m.render(200) for m in newer]})
            if key == self.mind.focus:
                self.deferred.extend(m for m in newer if m not in self.deferred)
                for m in newer:
                    if m in self.pending.get(key, []):
                        self.pending[key].remove(m)
            return {"error": "写好之前对方又说了新的话（见上面的新消息），这条没发；看完再决定", "draft": lines}, False
        proactive = self.spoke_first(key)
        sent = await self.speak(key, lines, content, target, forced=forced)
        if isinstance(sent, dict):
            return sent, False
        if proactive and (initiative := getattr(self.hub, "initiative", None)):
            initiative.proactive_sent(key[1])
        if (life := getattr(self.hub, "life", None)) is not None and hasattr(life, "engaged"):
            life.engaged(self.tools._title(key))
        note = ""
        if args.get("attach_emoji") and key[0] == "wechat":
            from . import emoji
            found = emoji.pick(self.store, self.cfg.data_dir / "media", str(args["attach_emoji"]))
            if found:
                await self.send_image(key, found[0])
                note = f"，还发了表情（{found[1]}）"
            else:
                note = "，没有合适的表情包"
        preview = self.hub.is_preview(*key)
        self.store.turn(key, target, "reply", "preview" if preview else "sent", preview, cue=analyze[:200],
                        turn_id=self.turn_id)
        said = lines + ([content] if content else [])
        if (args.get("after_reply") or "wait") == "continue":
            return {"result": f"已发出{note}", "lines": said}, False
        if args.get("wait_seconds") is not None:
            self.wait(args.get("wait_seconds"))
        return {"result": f"已发出{note}，本轮结束", "lines": said}, True

    def flood_room(self, key) -> int | None:
        """How many more messages this chat can take from me in the next while (None = no limit hit).
        A person doesn't machine-gun a chat: group 8 per 5 min; private 6 + what they said."""
        if not self.cfg.wechat.flood_guard:
            return None
        since = time.time() - 300
        mine = self.store.db.execute(
            "SELECT count(*) FROM messages WHERE channel=? AND chat=? AND ts>? "
            "AND json_extract(payload,'$.by_agent') AND json_extract(payload,'$.outgoing')", (*key, since)).fetchone()[0]
        if key[1].endswith("@chatroom"):
            allowance = 8
        else:
            theirs = self.store.db.execute(
                "SELECT count(*) FROM messages WHERE channel=? AND chat=? AND ts>? AND NOT json_extract(payload,'$.outgoing')",
                (*key, since)).fetchone()[0]
            allowance = min(16, 6 + theirs)
        room = allowance - mine
        if room > 4:
            return None
        # A question can sit further back than the last three lines: look at the recent window.
        asked = any(m.mentions_me or m.reply_to_me or ASK.search(m.text or "")
                    for m in self.store.recent(key, 10) if not m.outgoing)
        return max(room, 1 if asked else room)

    @staticmethod
    def verbatim(content: str, lines: list[str]) -> str:
        """`content` is for things that must go out exactly (code, a computed result, a link).
        Ordinary chat put there would be said twice next to what the replyer wrote."""
        if not content:
            return ""
        import re as _re
        # Dates and real numbers are facts: a long answer full of them is not "ordinary chat"
        # just because its digit density is lower than a code block's.
        exact = ("`" * 3 in content or _re.search(r"https?://", content)
                 or _re.search(r"\d{4}\s*年|\d{1,2}\s*月|\d{1,2}\s*日", content)
                 or _re.search(r"\d{3,}", content)
                 or sum(ch.isdigit() or ch in "=+-*/^()[]{}<>_." for ch in content) >= max(6, len(content) // 6)
                 or _re.search(r"\b(?:def|import|print|return|Traceback|Error)\b", content))
        if not exact:
            return ""
        def grams(t):
            t = "".join(t.split())
            return {t[i:i + 2] for i in range(len(t) - 1)}
        said = grams(" ".join(lines))
        mine = grams(content)
        if said and mine and len(said & mine) / len(mine) > 0.6:
            return ""          # the replyer already said it
        return content

    def spoke_first(self, key) -> bool:
        """Nobody in this chat was waiting for me: saying something now is starting a conversation."""
        recent = self.store.recent(key, 12)
        theirs = [m for m in recent if not m.outgoing]
        if not theirs:
            return True
        return time.time() - theirs[-1].ts > 30 * 60 and (not recent or recent[-1].outgoing
                                                          or time.time() - recent[-1].ts > 30 * 60)

    def seen_target(self, key, target, everything: bool = False):
        """The message the channel checks freshness against: the newest one I have actually seen
        (or everything so far, once I decided to send regardless), not the one I happen to answer."""
        if key[0] != "wechat" or target is None:
            return target
        limit = None if everything else self.mind.state.screen_until if key == self.mind.focus else self.turn_started
        ids = [int(m.msg_id) for m in self.store.recent(key, 40)
               if m.msg_id.isdecimal() and (limit is None or m.ts <= limit)]
        if str(target.msg_id).isdecimal():
            ids.append(int(target.msg_id))
        if not ids:
            return target
        import dataclasses
        return dataclasses.replace(target, msg_id=str(max(ids)))

    async def speak(self, key, lines: list[str], content: str, target_id: str, forced: bool = False):
        from ..rhythm import Rhythm
        target = next((m for m in reversed(self.store.recent(key, 40)) if m.msg_id == target_id), None) \
            or self.hub._target(key)
        style = self.hub.agent.baseline()
        rhythm = Rhythm(self.cfg.rhythm)
        out = list(lines) + ([content] if content else [])
        # Reaction time: sampled from the owner's real reply latency, minus the time already spent thinking.
        react = min(12.0, max(0.0, rhythm.latency(style) - (time.time() - self.turn_started)))
        for i, line in enumerate(out):
            await asyncio.sleep(rhythm.gap(line, style) if i else max(react, min(3.0, rhythm.gap(line, style))))
            if (not i and not forced and react > 1 and self.stale_drops.get(key, 0) < 1
                    and (newer := self.newer(key, self.mind.state.screen_until)) and key == self.mind.focus):
                self.stale_drops[key] = self.stale_drops.get(key, 0) + 1
                self.deferred.extend(m for m in newer if m not in self.deferred)
                return {"error": "正要发的时候对方又说话了，这条没发；看完新消息再决定"
                                 "（再写一次就会照发，不用等他说完）", "draft": out}
            if reason := self.blocked(key):
                return {"error": f"发到一半停下：{reason}", "sent": i}
            # Once the first bubble is out, the rest of what I was typing goes out too.
            fresh = self.seen_target(key, target, everything=bool(i) or forced)
            try:
                await self.hub.deliver(fresh, line)
            except DeliveryError as error:
                if error.code != "stale_reply":
                    raise
                self.stale_drops[key] = self.stale_drops.get(key, 0) + 1
                if key == self.mind.focus:
                    newer = self.newer(key, self.mind.state.screen_until)
                    self.deferred.extend(m for m in newer if m not in self.deferred)
                return {"error": "正要发的时候对方又说话了，这条没发；看完新消息再决定"
                                 "（再写一次就会照发）", "draft": out[i:], "sent": i}
        self.event("reply", {"chat": list(key), "lines": out, "preview": self.hub.is_preview(*key)})
        # Like a person after sending: keep the chat open a little while for the answer.
        self.attending, self.attending_until = key, time.time() + (60 if key[1].endswith("@chatroom") else 120)
        return len(out)

    async def send_image(self, key, path: str, caption: str = "") -> str:
        if reason := self.blocked(key):
            return f"没发：{reason}"
        await self.hub.deliver_image(self.hub._target(key), path, caption=caption)
        self.event("image", {"chat": list(key), "path": path, "caption": caption})
        return "preview" if self.hub.is_preview(*key) else "sent"
