"""Twin's single main loop: one person handling one chat at a time.

What a person does when the phone buzzes, step by step:
1. notice — a banner; wait until the burst stops (MaiBot's per-chat debounce), no thinking;
2. attention — open one chat (private / @me first, then whoever waited longest);
3. read & decide — that chat's screen verbatim + own earlier thinking there, other chats
   only as gist and banners: one planner call, more only when it uses a tool;
4. say — the replyer writes it in the owner's voice: one call;
5. glance before sending — newer messages there hold the draft back (rule check);
6. put the phone down — the chat's context is saved and compacted later.

The planner/tool loop, reply/wait semantics and compaction follow MaiBot's Maisaka
(GPL-3.0); attention, working memory, life and tools are Twin's.
Every step lands in the brain timeline (the console's main-loop view) and traces.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from uuid import uuid4

from ..events import Message
from . import prompts
from .context import ChatIds, FocusContext
from .debounce import Debouncer
from .tools import Toolbox

log = logging.getLogger(__name__)
MAX_ROUNDS = 8
MAIN = ("focus", "main")
CHAT_KINDS = ("heard", "said", "owner")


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
        self.contexts: dict[tuple, FocusContext] = {}
        self.current: tuple | None = None
        self.internal_due: dict[tuple, list[str]] = {}
        self.tools = Toolbox(self)
        self.debouncers: dict[tuple, Debouncer] = {}
        self.pending: dict[tuple, list[Message]] = {}
        self.known: set[tuple] = set()          # (channel, chat, msg_id) already in context
        self.wake = asyncio.Event()
        self.wait_until: float | None = None
        self.consecutive_waits = 0
        self.turn_id = ""
        self.task: asyncio.Task | None = None
        self.busy = False
        self.closed = False

    # -- lifecycle ----------------------------------------------------------------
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
        for ctx in self.contexts.values():
            ctx.save()

    def ctx(self, key, before: float | None = None) -> FocusContext:
        """A chat's context; opening it the first time shows the screenful above the new messages."""
        key = tuple(key)
        if key not in self.contexts:
            ctx = FocusContext(self.store, self.cfg.agent.owner_name, key, self.ids)
            if not ctx.entries:
                cutoff = before if before is not None else time.time()
                screen = [m for m in self.store.recent(key, 24) if m.ts < cutoff]
                if screen:
                    ctx.add_messages(screen)
                    for m in screen:
                        self.known.add((m.channel, m.chat_id, m.msg_id))
            self.contexts[key] = ctx
        return self.contexts[key]

    def event(self, kind: str, payload: dict):
        self.hub.brain.record(f"focus.{kind}", payload)

    # -- input --------------------------------------------------------------------
    def offer(self, m: Message):
        """Every stored message of a chat in scope: incoming, the owner's own, the agent's echoes."""
        ident = (m.channel, m.chat_id, m.msg_id)
        if ident in self.known or m.kind == "system":
            return
        self.known.add(ident)
        self.ensure_running()
        if m.outgoing:
            # The owner's (or our own) words are on that chat's screen; they don't wake the planner.
            if self.pending.get(m.key):
                self.pending[m.key].append(m)
            elif m.key in self.contexts or self.store.recent(m.key, 1):
                self.ctx(m.key, before=m.ts).add_messages([m])
            return
        self.pending.setdefault(m.key, []).append(m)
        deb = self.debouncers.setdefault(m.key, Debouncer())
        reason = deb.observe(author=m.sender_id or m.sender_name, arrival=m.ts, now=time.time(),
                             is_bare_image=m.kind == "image" and not m.quote, is_pure_emoji=m.kind == "sticker",
                             at_me=m.mentions_me or m.reply_to_me or not m.is_group, is_group=m.is_group)
        self.event("debounce", {"chat": list(m.key), "msg_id": m.msg_id, "reason": reason,
                                "due_in": round((deb.deadline or 0) - time.time(), 2)})
        if self.wait_until is not None and (m.mentions_me or m.reply_to_me or not m.is_group):
            self.finish_wait("有人找我")
        self.wake.set()

    def internal(self, text: str, key: tuple):
        """Life, initiative or the owner's console asking for a look at a chat ("参与讨论")."""
        self.internal_due.setdefault(tuple(key), []).append(text)
        self.ensure_running()
        self.wake.set()

    def due_chats(self, now: float) -> list[tuple]:
        """Chats whose burst has settled, most pressing first (private / @me, then oldest)."""
        due = [k for k, d in self.debouncers.items() if self.pending.get(k) and d.due(now)]
        due += [k for k in self.internal_due if k not in due]

        def pressing(key):
            msgs = self.pending.get(key, [])
            direct = any(m.mentions_me or m.reply_to_me or not m.is_group for m in msgs) or key in self.internal_due
            first = min((m.ts for m in msgs), default=now)
            return (0 if direct else 1, first)
        return sorted(due, key=pressing)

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

    def finish_wait(self, reason: str):
        if self.wait_until is None:
            return
        key = self.wait_key
        self.wait_until = None
        if key is not None:
            self.internal(prompts.WAIT_DONE.format(reason=reason), key)
        self.event("wait_end", {"reason": reason})

    wait_key: tuple | None = None

    # -- the loop -------------------------------------------------------------------
    async def run(self):
        while not self.closed:
            now = time.time()
            if self.wait_until is not None and now >= self.wait_until:
                self.finish_wait("等待到期")
            due = self.due_chats(now)
            if due:
                key = due[0]
                batch = self.take(key)
                notes = self.internal_due.pop(key, [])
                ctx = self.ctx(key, before=min((m.ts for m in batch), default=None))
                ctx.add_messages(batch)
                for note in notes:
                    ctx.add_internal(f"[内部] {note}", [self.ids.of(key)])
                self.event("open", {"chat": list(key), "title": self.tools._title(key), "messages": len(batch),
                                    "waiting": [self.tools._title(k) for k in due[1:]]})
                if any(not m.outgoing for m in batch) or notes:
                    try:
                        await self.turn(key)
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        log.exception("focus turn failed")
                        self.event("error", {"chat": list(key), "error": f"{type(error).__name__}: {error}"[:500]})
                ctx.save()
                continue
            deadline = self.next_deadline()
            self.wake.clear()
            try:
                timeout = None if deadline is None else max(0.05, deadline - time.time())
                await asyncio.wait_for(self.wake.wait(), timeout)
            except asyncio.TimeoutError:
                pass

    # -- one turn: up to MAX_ROUNDS planner requests ---------------------------------
    def state_tail(self, key) -> str:
        from ..agent import _clocks
        ctx = self.contexts[key]
        lines = [prompts.STATE_HEAD, ctx.header(self.cfg)]
        lines.append("时间：" + " / ".join(f"{k} {v}" for k, v in _clocks(time.time()).items()))
        life = getattr(self.hub, "life", None)
        doing = life.describe() if life else {}
        if doing:
            lines.append(f"此刻在干嘛：{doing.get('activity')}（{doing.get('note', '')}，{doing.get('since')}–{doing.get('until')}）")
        if self.cfg.exploration.interests:
            lines.append("最近感兴趣的：" + "、".join(self.cfg.exploration.interests))
        stream = getattr(self.hub, "stream", None)
        if stream:
            # Only the parts that are not chat messages (those are already in the context above).
            rows = self.store.db.execute(
                "SELECT ts, kind, title, text FROM stream WHERE kind NOT IN (?,?,?) ORDER BY id DESC LIMIT 12",
                CHAT_KINDS).fetchall()
            if rows:
                lines.append("脑子里的事：\n" + "\n".join(stream._line(*r) for r in reversed(rows)))
            # Gist of other chats in the last hours (this chat's own lines are on the screen above).
            gist = self.store.db.execute(
                "SELECT ts, kind, title, text FROM stream WHERE kind IN (?,?,?) AND ts > ? "
                "AND NOT (channel=? AND chat=?) ORDER BY id DESC LIMIT 10",
                (*CHAT_KINDS, time.time() - 6 * 3600, *key)).fetchall()
            if gist:
                lines.append("别的聊天里最近的事（只记得大概）：\n" + "\n".join(stream._line(*r) for r in reversed(gist)))
            threads = stream.threads()
            if threads:
                lines.append("答应了还没办的事（open_threads）：" + json.dumps(threads, ensure_ascii=False))
        memory = self.hub.agent.relationship(key)
        if memory:
            lines.append(f"对这个聊天/这个人的印象：{memory[:600]}")
        banners = []
        for other, msgs in self.pending.items():
            incoming = [m for m in msgs if not m.outgoing]
            if other != key and incoming:
                last = incoming[-1]
                banners.append(f"「{last.chat_title or other[1]}」(chat={self.ids.of(other)}) {last.sender_name}: "
                               f"{last.render(40)}" + (f" 等{len(incoming)}条" if len(incoming) > 1 else ""))
        if banners:
            lines.append("手机上弹出来的别的聊天：\n" + "\n".join(banners[-6:]))
        if self.store.muted(key):
            lines.append("（主人接管了这个聊天，不要发言）")
        lines.append(prompts.TURN)
        if self.consecutive_waits >= 3:
            lines.append(prompts.WAIT_REMINDER)
        return "\n".join(lines)

    def system(self) -> str:
        persona = self.cfg.agent.persona.strip() or "（没有额外设定）"
        return prompts.PLANNER.format(name=self.cfg.agent.owner_name, persona=persona)

    async def turn(self, key):
        self.turn_id = uuid4().hex
        self.current = tuple(key)
        ctx = self.contexts[self.current]
        self.busy = True
        self.store.trace(self.turn_id, MAIN, "turn_start", {"chat": list(key), "context_chars": ctx.size()})
        try:
            if ctx.needs_compaction():
                ok = await ctx.compact(self.llm)
                self.event("compaction", {"chat": list(key), "ok": ok, "chars": ctx.size()})
            for round_no in range(MAX_ROUNDS):
                if round_no and self.pending.get(key) and self.debouncers.get(key) and self.debouncers[key].due(time.time()):
                    # They kept talking while I was busy: it joins this request, no interruption.
                    ctx.add_messages(self.take(key))
                    ctx.add_internal(prompts.REPLAN)
                    self.event("batch", {"chat": list(key), "joined": True})
                tail = self.state_tail(key)
                request = [{"role": "system", "content": self.system()}, *ctx.wire(),
                           {"role": "user", "content": tail}]
                tools = self.tools.specs()
                self.store.trace(self.turn_id, MAIN, "planner_request", {
                    "round": round_no, "chat": list(key), "tail": tail, "context_entries": len(ctx.entries),
                    "context_chars": ctx.size(), "tools": [t["function"]["name"] for t in tools]})
                self.event("planner", {"round": round_no, "chat": list(key), "context_chars": ctx.size()})
                started = time.time()
                message = await self.llm.chat(request, tools)
                calls = message.get("tool_calls") or []
                ctx.add_step(message, self._chats_of(calls))
                self.store.trace(self.turn_id, MAIN, "planner_response", {
                    "round": round_no, "content": message.get("content") or "",
                    "reasoning": message.get("reasoning_content") or "", "seconds": round(time.time() - started, 2),
                    "calls": [{"name": c["function"]["name"], "args": c["function"].get("arguments", "")}
                              for c in calls]})
                self.event("thought", {"round": round_no, "chat": list(key),
                                       "content": (message.get("content") or "")[:800],
                                       "calls": [c["function"]["name"] for c in calls]})
                if not calls:
                    break
                paused = False
                for call in calls:
                    paused = await self.execute(call, ctx) or paused
                ctx.save()
                if paused:
                    break
        finally:
            self.busy = False
            self.current = None
            self.store.trace(self.turn_id, MAIN, "turn_end", {"chat": list(key), "context_chars": ctx.size()})

    def _chats_of(self, calls) -> list[str]:
        out = []
        for c in calls:
            try:
                chat = json.loads(c["function"].get("arguments") or "{}").get("chat")
            except json.JSONDecodeError:
                chat = None
            if chat and chat not in out:
                out.append(str(chat))
        return out

    async def execute(self, call: dict, ctx) -> bool:
        """Run one tool call; returns True when the round should pause (reply-then-wait / wait)."""
        name = call["function"]["name"]
        try:
            args = json.loads(call["function"].get("arguments") or "{}")
            if not isinstance(args, dict):
                raise ValueError("arguments must be an object")
        except (json.JSONDecodeError, ValueError) as error:
            ctx.add_result(call["id"], {"error": f"参数不是合法 JSON：{error}"}, [])
            return False
        chats = [str(args["chat"])] if args.get("chat") else []
        pause = False
        started = time.time()
        try:
            if name == "reply":
                result, pause = await self.reply(args)
            elif name == "wait":
                result, pause = self.wait(args.get("seconds")), True
            elif name in {"chat_history", "list_chats", "open_chat", "search_messages", "web_search", "web_lookup",
                          "python", "pip_install", "python_reset", "draw_meme", "note_todo", "done_todo",
                          "tell_owner", "recall"} and any(s["function"]["name"] == name for s in self.tools.specs()):
                result = await getattr(self.tools, name)(**args)
            else:
                result = {"error": f"没有这个工具：{name}"}
        except TypeError as error:
            result = {"error": f"参数不对：{error}"}
        except ValueError as error:
            result = {"error": str(error)}
        ctx.add_result(call["id"], result, chats)
        self.store.trace(self.turn_id, MAIN, "tool", {"tool": name, "args": args, "result": result,
                                                      "seconds": round(time.time() - started, 2)})
        self.event("tool", {"tool": name, "args": {k: (str(v)[:300]) for k, v in args.items()},
                            "result": json.dumps(result, ensure_ascii=False)[:600]})
        if name != "wait":
            self.consecutive_waits = 0
        return pause

    def wait(self, seconds) -> dict:
        if seconds is None or seconds == "":
            self.wait_until = None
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

    # -- speaking ---------------------------------------------------------------------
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
        other = self.ctx(key)
        seen = other.seen if (key == self.current or other.entries) else time.time()
        analyze = str(args.get("chat_anlyze") or "")
        style = str(args.get("reply_style") or "简短表达")
        target = str(args.get("msg_id") or "").split(":")[-1]
        raw, trace = await replyer.write(self, key, analyze=analyze, style=style, target=target)
        baseline = self.hub.agent.baseline()
        limit = 3 if key[1].endswith("@chatroom") else 4
        if style == "长回复":
            limit += 2
        lines = bubbles(raw, baseline, limit, corpus=None) if raw.strip() else []
        content = str(args.get("content") or "").strip()
        self.store.trace(self.turn_id, key, "reply_request", {**trace, "analyze": analyze, "style": style,
                                                             "target": target, "lines": lines, "content": content})
        if self.cat_mode(key):
            from .. import cat_mode
            lines = [x for x in lines if not cat_mode.breaks_character(x)]
        if not lines and not content:
            return {"error": "嘴没写出东西（可能是觉得不该说），这次就不发了"}, False
        # Pre-send recheck: someone spoke after what this reply was written from.
        if newer := self.newer(key, seen):
            self.event("stale", {"chat": list(key), "newer": [m.msg_id for m in newer], "draft": lines})
            self.store.trace(self.turn_id, key, "delivery_skipped", {"reason": "newer_message", "draft": lines,
                                                                     "newer": [m.render(200) for m in newer]})
            return {"error": "写好之前对方又说了新的话，这条没发；看看新消息再决定",
                    "draft": lines, "newer": [m.render(200) for m in newer]}, False
        sent = await self.speak(key, lines, content, target)
        if isinstance(sent, dict):
            return sent, False
        emoji_note = ""
        if args.get("attach_emoji") and key[0] == "wechat":
            from . import emoji
            found = emoji.pick(self.store, self.cfg.data_dir / "media", str(args["attach_emoji"]))
            if found:
                await self.send_image(key, found[0])
                emoji_note = f"，还发了表情（{found[1]}）"
            else:
                emoji_note = "，没有合适的表情包"
        preview = self.hub.is_preview(*key)
        self.store.turn(key, target, "reply", "preview" if preview else "sent", preview, cue=analyze[:200],
                        turn_id=self.turn_id)
        after = args.get("after_reply") or "wait"
        if after == "continue":
            return {"result": f"已发出 {sent} 条{emoji_note}", "lines": lines}, False
        if args.get("wait_seconds") is not None:
            self.wait(args.get("wait_seconds"))
        return {"result": f"已发出 {sent} 条{emoji_note}，本轮结束", "lines": lines}, True

    async def speak(self, key, lines: list[str], content: str, target_id: str):
        target = next((m for m in reversed(self.store.recent(key, 40)) if m.msg_id == target_id), None) \
            or self.hub._target(key)
        style = self.hub.agent.baseline()
        from ..rhythm import Rhythm
        rhythm = Rhythm(self.cfg.rhythm)
        out = list(lines) + ([content] if content else [])
        start = time.time()
        for i, line in enumerate(out):
            await asyncio.sleep(rhythm.gap(line, style) if i else min(3.0, rhythm.gap(line, style)))
            if reason := self.blocked(key):
                return {"error": f"发到一半停下：{reason}", "sent": i}
            await self.hub.deliver(target, line)
        # Our own lines join the context now (their channel echoes are skipped by msg_id).
        mine = [m for m in self.store.recent(key, len(out) + 5) if m.outgoing and m.by_agent and m.ts >= start - 1]
        for m in mine:
            self.known.add((m.channel, m.chat_id, m.msg_id))
        if mine:
            self.ctx(key).add_messages(mine)
        self.event("reply", {"chat": list(key), "lines": out, "preview": self.hub.is_preview(*key)})
        return len(out)

    async def send_image(self, key, path: str) -> str:
        if reason := self.blocked(key):
            return f"没发：{reason}"
        await self.hub.deliver_image(self.hub._target(key), path)
        self.event("image", {"chat": list(key), "path": path})
        return "preview" if self.hub.is_preview(*key) else "sent"
