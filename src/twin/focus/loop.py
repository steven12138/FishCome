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
import time
from uuid import uuid4

from ..events import Message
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
              "pip_install", "python_reset", "draw_meme", "note_todo", "done_todo", "tell_owner", "recall",
              "discover_tools"}


def _flash(cfg, fallback):
    """Tool calling and writing run on deepseek-flash (native function calling)."""
    if cfg.secret("DEEPSEEK_API_KEY"):
        from ..llm import _backend
        return _backend(cfg, "deepseek", cfg.llm.deepseek_model or "deepseek-flash", "none")
    return fallback


class FocusLoop:
    def __init__(self, hub):
        self.hub = hub
        self.cfg = hub.agent.cfg
        self.store = hub.agent.store
        self.llm = _flash(self.cfg, hub.agent.llm)
        self.ids = ChatIds(self.store)
        self.mind = MindContext(self.store, self.ids)
        from .memory import Memory
        self.memory = Memory(self.store, self.llm)
        self.mind.memory = self.memory
        stream = getattr(hub, "stream", None)
        if stream is not None:
            self.mind.on_promise = lambda title, text: (
                None if any(t.get("todo") == text for t in stream.threads()) else stream.promise(title, text))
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
        """Following the owner's hours: asleep means the phone stays face down until waking."""
        life = getattr(self.hub, "life", None)
        return bool(self.cfg.mind.presence and life and getattr(life, "resting", False))

    def due_chats(self, now: float) -> list[tuple]:
        if self.asleep():
            return []
        due = [k for k, d in self.debouncers.items() if self.pending.get(k) and d.due(now)]
        due += [k for k in self.internal_due if k not in due]

        def pressing(key):
            msgs = self.pending.get(key, [])
            direct = key in self.internal_due or any(m.mentions_me or m.reply_to_me or not m.is_group for m in msgs)
            watching = key == self.attending and now < self.attending_until
            return (0 if watching else 1 if direct else 2, min((m.ts for m in msgs), default=now))
        return sorted(due, key=pressing)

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
        """Idle for a while with promises still open: think of them, like "oh right, I still have to…"."""
        if now - self.last_activity < 20 * 60 or now - self.last_todo_check < 3600 or self.asleep() or self.busy:
            return
        stream = getattr(self.hub, "stream", None)
        threads = stream.threads() if stream else []
        self.last_todo_check = now
        if not threads:
            return
        listed = "\n".join(f"- #{t['id']}（{t['since']}，{t['chat']}）{t['todo']}" for t in threads[:6])
        self.internal("空下来了，想起还有答应了没办的事：\n" + listed +
                      "\n能用工具办的就去办（比如去那个聊天问、查个东西），办完回原来的聊天说一声，再 done_todo；"
                      "办不了或者已经不需要了也划掉。", None)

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
        return min(times) if times else None

    async def run(self):
        while not self.closed:
            now = time.time()
            if self.wait_until is not None and now >= self.wait_until:
                self.finish_wait("等待到期")
            due = self.due_chats(now)
            if not due:
                self.memory.maybe_reflect(self.mind.state.episodes, now - self.last_activity)
                self.maybe_urge(now)
                self.maybe_todos(now)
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
                await self.turn(key)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.exception("focus turn failed")
                self.event("error", {"chat": list(key), "error": f"{type(error).__name__}: {error}"[:500]})
            self.last_activity = time.time()
            if key != MAIN:
                speakers = list({m.sender_id: m.sender_name for m in self.store.recent(key, 40)
                                 if not m.outgoing and m.sender_id}.items())
                self.memory.refresh_profiles(key, speakers)
            self.mind.save()

    # -- 3. read & decide --------------------------------------------------------------------
    def system(self) -> str:
        from .tools import CAPABILITY_NOTE
        persona = self.cfg.agent.persona.strip() or "（没有额外设定）"
        return prompts.PLANNER.format(name=self.cfg.agent.owner_name, persona=persona) + "\n\n" + CAPABILITY_NOTE

    def people(self, key) -> str:
        """Who is in front of me: the relationship with this chat, and in a group, with the speakers."""
        if key == MAIN:
            return ""
        parts = [f"和这个聊天：{self.memory.familiarity(key)}"]
        if not key[1].endswith("@chatroom") and (attitude := self.memory.warmth_words(key[1])):
            parts.append(f"ta 最近对你：{attitude}")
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
                    parts.append(f"小档案 {profile}" + (f"（最近对你{attitude}）" if attitude else ""))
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
        if self.cfg.exploration.interests:
            lines.append("最近感兴趣的：" + "、".join(self.cfg.exploration.interests))
        lines.append(f"心情：{self.memory.mood_words()}")
        stream = getattr(self.hub, "stream", None)
        if stream:
            threads = stream.threads()
            if threads:
                lines.append("答应了还没办的事（open_threads，用 done_todo 划掉）：" + json.dumps(threads, ensure_ascii=False))
        banners = []
        for other, msgs in self.pending.items():
            if other != key and msgs:
                last = msgs[-1]
                banners.append(f"「{last.chat_title or other[1]}」(chat={self.ids.of(other)}) {last.sender_name}: "
                               f"{last.render(40)}" + (f" 等{len(msgs)}条" if len(msgs) > 1 else ""))
        if banners:
            lines.append("手机上弹出来的别的聊天：\n" + "\n".join(banners[-6:]))
        if key != MAIN and key[1].endswith("@chatroom") and (echo := self.group_echo(key)):
            lines.append(echo)
        lines.append("现在没有打开聊天；要说话就在 reply 里写 chat 编号" if key == MAIN
                     else f"当前打开的聊天编号：{self.ids.of(key)}")
        if key != MAIN and self.store.muted(key):
            lines.append("（主人接管了这个聊天，不要发言）")
        lines.append(prompts.TURN)
        if self.consecutive_waits >= 3:
            lines.append(prompts.WAIT_REMINDER)
        return "\n".join(lines)

    async def turn(self, key):
        self.turn_id = uuid4().hex
        self.turn_started = time.time()
        self.current = tuple(key)
        self.busy = True
        self.memory.begin_session()
        if key == MAIN:
            # Nothing open: whatever it does is about other chats, so the social tools are in hand.
            self.loaded_tools = ["list_chats", "open_chat", "search_messages"]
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
                request = self.mind.wire(self.system(), self.people(key), tail)
                tools = self.tools.specs()
                self.store.trace(self.turn_id, MAIN, "planner_request", {
                    "round": round_no, "chat": list(key), "messages": request,
                    "tools": [t["function"]["name"] for t in tools]})
                self.event("planner", {"round": round_no, "chat": list(key), "chars": sum(len(m.get("content") or "") for m in request)})
                started = time.time()
                message = await self.llm.chat(request, tools)
                calls = message.get("tool_calls") or []
                self.mind.add_step(message)
                self.store.trace(self.turn_id, MAIN, "planner_response", {
                    "round": round_no, "content": message.get("content") or "",
                    "reasoning": message.get("reasoning_content") or "", "seconds": round(time.time() - started, 2),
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
        try:
            if name == "reply":
                result, pause = await self.reply(args)
            elif name == "wait":
                result, pause = self.wait(args.get("seconds")), True
            elif name in CHAT_TOOLS and name in self.tools.allowed():
                result = await getattr(self.tools, name)(**args)
            else:
                result = {"error": f"没有这个工具：{name}"}
        except TypeError as error:
            result = {"error": f"参数不对：{error}"}
        except ValueError as error:
            result = {"error": str(error)}
        except asyncio.CancelledError:
            self.mind.add_result(call["id"], {"error": "被打断了"})
            raise
        except Exception as error:   # a failing tool must still answer its call, or the context breaks
            log.exception("focus tool %s failed", name)
            result = {"error": f"{name} 出错了：{type(error).__name__}: {error}"[:400]}
        self.mind.add_result(call["id"], result)
        self.store.trace(self.turn_id, MAIN, "tool", {"tool": name, "args": args, "result": result,
                                                      "seconds": round(time.time() - started, 2)})
        self.event("tool", {"tool": name, "args": {k: str(v)[:300] for k, v in args.items()},
                            "result": json.dumps(result, ensure_ascii=False)[:600]})
        if name != "wait":
            self.consecutive_waits = 0
        return pause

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
        self.consecutive_waits += 1
        self.wait_until = time.time() + seconds
        self.wait_key = self.current
        self.event("wait", {"seconds": seconds})
        return {"result": f"{seconds} 秒后再看一眼；有人找我会提前醒"}

    # -- 4./5. say, glance before sending ------------------------------------------------------
    def cat_mode(self, key) -> bool:
        if key[0] != "wechat" or not self.cfg.wechat.cat_mode_enabled or key[1].endswith("@chatroom"):
            return False
        override = self.store.cat_override(key)
        return bool(override and override[0])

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
        raw, trace = await replyer.write(self, key, analyze=analyze, style=style, target=target)
        limit = (3 if key[1].endswith("@chatroom") else 4) + (2 if style == "长回复" else 0)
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
                return {"error": "这几分钟在这个聊天里已经说得够多了，等对方回了再说（真被直接问到可以只回一句）"}, False
            lines = lines[:room]
        if newer := self.newer(key, seen):
            self.event("stale", {"chat": list(key), "newer": [m.render(80) for m in newer], "draft": lines})
            self.store.trace(self.turn_id, key, "delivery_skipped", {"reason": "newer_message", "draft": lines,
                                                                     "newer": [m.render(200) for m in newer]})
            if key == self.mind.focus:
                self.deferred.extend(m for m in newer if m not in self.deferred)
                for m in newer:
                    if m in self.pending.get(key, []):
                        self.pending[key].remove(m)
            return {"error": "写好之前对方又说了新的话（见上面的新消息），这条没发；看完再决定", "draft": lines}, False
        sent = await self.speak(key, lines, content, target)
        if isinstance(sent, dict):
            return sent, False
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
        asked = any(m.mentions_me or m.reply_to_me or (not m.is_group and ("?" in m.text or "？" in m.text))
                    for m in self.store.recent(key, 3) if not m.outgoing)
        return max(room, 1 if asked else room)

    @staticmethod
    def verbatim(content: str, lines: list[str]) -> str:
        """`content` is for things that must go out exactly (code, a computed result, a link).
        Ordinary chat put there would be said twice next to what the replyer wrote."""
        if not content:
            return ""
        import re as _re
        exact = ("`" * 3 in content or _re.search(r"https?://", content)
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

    async def speak(self, key, lines: list[str], content: str, target_id: str):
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
            if not i and react > 1 and (newer := self.newer(key, self.mind.state.screen_until)) and key == self.mind.focus:
                self.deferred.extend(m for m in newer if m not in self.deferred)
                return {"error": "正要发的时候对方又说话了，这条没发；看完新消息再决定", "draft": out}
            if reason := self.blocked(key):
                return {"error": f"发到一半停下：{reason}", "sent": i}
            await self.hub.deliver(target, line)
        self.event("reply", {"chat": list(key), "lines": out, "preview": self.hub.is_preview(*key)})
        # Like a person after sending: keep the chat open a little while for the answer.
        self.attending, self.attending_until = key, time.time() + (60 if key[1].endswith("@chatroom") else 120)
        return len(out)

    async def send_image(self, key, path: str) -> str:
        if reason := self.blocked(key):
            return f"没发：{reason}"
        await self.hub.deliver_image(self.hub._target(key), path)
        self.event("image", {"chat": list(key), "path": path})
        return "preview" if self.hub.is_preview(*key) else "sent"
