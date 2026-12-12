"""Twin's single main loop: one person, one context, one chat open at a time.

What a person does when the phone buzzes, step by step:
1. notice — a banner; wait until the burst stops (MaiBot's per-chat debounce). No thinking.
2. attention — open one chat: private / @me first, then whoever waited longest. The others
   stay as banners.
3. read & decide — the one context (identity, people, facts, what happened, this chat's
   screen, this session's scratch, now): one planner call; more only when it uses a tool.
4. say — the replyer writes it in the owner's voice: one call per reply.
5. glance before sending — lines arriving mid-thought queue instead of cutting in. Before a reply
   goes out the writer looks at them next to the draft once and decides: send, adjust, or drop it
   (someone already answered). Then it goes; what's left in the queue is the next turn's batch.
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
from .tools import CATALOG, Toolbox, check_args

from ..llm.usage import doing

log = logging.getLogger(__name__)
MAX_ROUNDS = 8
MAIN = ("focus", "main")
SCRATCH_BUDGET = 14000      # this session's thinking/tool results; over it, condense and redraw
AGENDA_SHOWN = 8            # intentions listed in every turn; the rest are counted
PEOPLE_BUDGET = 1500        # people module
CHAT_TOOLS = {"browse", "chat_history", "list_chats", "open_chat", "search_messages", "web_search", "web_lookup", "python",
              "pip_install", "python_reset", "draw_meme", "send_meme", "browse_memes", "save_meme", "send_image", "note_todo", "done_todo", "postpone_todo",
              "cancel_todo", "note_knowledge", "edit_memory", "remember", "feel", "cat_mode", "tell_owner", "recall",
              "discover_tools", "read_news"}
# A direct question need not end with "?": Chinese asks with 吗/呢/怎么/为什么… and often omits punctuation.


def _chain(cfg, role: str, effort: str):
    """The role's models in order ([llm] focus_backend + focus_fallback, writer_backend +
    writer_fallback), each tried when the one before errors or runs out. One that can't answer at
    all (no key, not logged in, no CLI) is left out up front. None when nothing is usable."""
    from ..llm import _backend, services
    from ..llm.fallback import FallbackLLM
    built = []
    for value in services.chain(cfg, role):
        ok, why = services.ready(cfg, value)
        try:
            if not ok:
                raise ValueError(why)
            llm = _backend(cfg, value, "", effort)
        except Exception as error:
            log.warning("%s: %s unusable (%s), skipped", role, value, error)
            continue
        if all(b.name != llm.name for b in built):
            built.append(llm)
    if not built:
        return None
    return built[0] if len(built) == 1 else FallbackLLM(built)


def _flash(cfg, fallback):
    """Tool calling and writing: the main loop's chain; the agent's own model if none of it is usable."""
    return _chain(cfg, "focus", cfg.llm.focus_effort) or fallback


def _writer(cfg, mind):
    """What writes the words that go out: its own chain; "" (or nothing usable in it) = the same
    models as thinking."""
    inner = getattr(mind, "llm", mind)          # unwrap the meter
    if not getattr(cfg.llm, "writer_backend", ""):
        return inner
    return _chain(cfg, "writer", "none") or inner


class FocusLoop:
    def __init__(self, hub):
        self.hub = hub
        self.cfg = hub.agent.cfg
        self.store = hub.agent.store
        from ..llm.usage import MeteredLLM
        self.llm = MeteredLLM(None, self.store, kind="focus")
        # The mouth can be a different model from the mind: [llm] writer_backend.
        self.writer = MeteredLLM(None, self.store, kind="writer")
        self.reload_models()
        # Every model call shows up in the console's main-loop timeline: who answered, what for, raw.
        for meter in (self.llm, self.writer, getattr(hub.agent, "llm", None)):
            if isinstance(meter, MeteredLLM):
                meter.sink = lambda record: self.event("model", record)
        self.ids = ChatIds(self.store)
        self.mind = MindContext(self.store, self.ids)
        from .memory import Memory
        self.embedder = None
        if self.cfg.mind.embeddings:
            from .embed import Embedder
            self.embedder = Embedder(self.store, self.cfg.mind.embed_model, self.cfg.data_dir / "models")
        self.last_vector_sync = 0.0
        self.tidied_for = 0.0
        self.memory = Memory(self.store, self.llm, bonds={i: 1.0 for i in self.cfg.agent.owner_ids},
                             embedder=self.embedder)
        self.mind.memory = self.memory
        self.mind.cfg = self.memory.cfg = self.cfg      # cfg.mind.memory_v2: the memory version, switchable live
        from .emoji import Shelf
        self.shelf = Shelf(self.store, self.cfg.data_dir / "media", self.embedder)
        self.shelf_stocked = 0.0
        self.shelf_noted = 0.0         # last time a few stickers got their "when to use" written
        try:
            self.shelf.stock()              # what's already in the chats, before the first turn
        except Exception as error:
            log.warning("meme shelf: initial stocking failed: %s", error)
        # The fine-tuned mouth (docs/FINETUNE.md): its local server follows the console switch.
        from .gem import Gem
        self.gem = Gem(self)
        try:
            log.info("gem: %s", self.gem.sync())
        except Exception as error:
            log.warning("gem: server sync failed: %s", error)
        self.memory.me =" / ".join(dict.fromkeys(
            n for n in (self.cfg.agent.self_identity.strip(), self.cfg.agent.owner_name.strip()) if n))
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
        try:
            from . import seed
            seed.apply(self.store, self.cfg.root / seed.SEED_FILE)     # the self that ships with the profile
        except Exception as error:
            log.warning("persona seed not applied: %s", error)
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
        self.opened_by: tuple | None = None
        self.task: asyncio.Task | None = None
        self.busy = False
        self.closed = False
        self.deferred: list[Message] = []
        self.loaded_tools: list[str] = []       # opened with discover_tools; cleared when the session ends
        self.failures: dict[tuple, int] = {}    # (tool, args) -> failures this turn
        self.stale_drops: dict[tuple, int] = {}
        self.leisure_log: list[float] = []
        self.leisure_turn = False
        self.looked_up = False
        self.browse_steps = 0                   # browse calls this turn: each one earns a planner round
        self.read_pages: dict[tuple, dict] = {}
        self.research_followup: tuple | None = None
        self.research_nudged = False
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
        # Debounce on when it reached us, not the message's own timestamp: a backlog synced late
        # (hours-old ts) would otherwise open a batch already long overdue.
        now = time.time()
        reason = deb.observe(author=m.sender_id or m.sender_name, arrival=now, now=now,
                             is_bare_image=m.kind == "image" and not m.quote, is_pure_emoji=m.kind == "sticker",
                             at_me=direct, is_group=m.is_group, mode="fast" if watching else "natural")
        if watching:
            reason += "；我正看着这个聊天"
        self.event("notice", {"chat": list(m.key), "title": m.chat_title, "who": m.sender_name,
                              "text": m.render(80), "debounce": reason,
                              "due_in": round((deb.deadline or now) - now, 2)})
        if self.wait_until is not None and direct:
            self.finish_wait("有人找我")
        self.wake.set()

    def restore(self, only_channel: str | None = None, window: float = 30 * 60) -> int:
        """After a restart the queue (pending + debouncers) is gone while the channel cursor has
        moved on: put back what people said in the last half hour that nobody answered yet."""
        now = time.time()
        restored = 0
        rows = self.store.db.execute(
            "SELECT channel, chat FROM messages WHERE ts > ? GROUP BY channel, chat", (now - window,)).fetchall()
        for channel, chat in rows:
            key = (channel, chat)
            if ((only_channel and channel != only_channel) or channel in self.store.SYNTHETIC
                    or not self.tools._allowed(key) or self.store.muted(key)):
                continue
            recent = [m for m in self.store.recent(key, 40) if m.kind not in ("system", "notification")]
            last_out = max((i for i, m in enumerate(recent) if m.outgoing), default=-1)
            # Seen already: a turn opened this chat after it (silence and preview replies included).
            looked = self.store.db.execute(
                "SELECT max(ts) FROM traces WHERE channel='focus' AND stage='turn_start' "
                "AND json_extract(payload,'$.chat[0]')=? AND json_extract(payload,'$.chat[1]')=?",
                key).fetchone()[0] or 0.0
            for m in recent[last_out + 1:]:
                ident = (m.channel, m.chat_id, m.msg_id)
                if m.ts > max(now - window, looked) and ident not in self.known:
                    self.offer(m)
                    restored += 1
        if restored:
            log.info("focus: %d unanswered message(s) back in the queue after restart", restored)
            self.event("restored", {"messages": restored})
        return restored

    def internal(self, text: str, key: tuple | None):
        """Life, initiative or the owner's console asking for a look at a chat (None: no chat, just thinking)."""
        self.internal_due.setdefault(tuple(key) if key else MAIN, []).append(text)
        self.ensure_running()
        self.wake.set()

    def forget_chat(self, key: tuple):
        """A blacklisted chat: drop whatever was waiting to be looked at there."""
        key = tuple(key)
        self.pending.pop(key, None)
        self.debouncers.pop(key, None)
        self.internal_due.pop(key, None)
        if self.attending == key:
            self.attending, self.attending_until = None, 0.0
        if self.wait_key == key:
            self.wait_until = self.wait_key = None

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
        intents = self.stream.actionable(now)
        if not intents:
            return
        listed = "\n".join(self.describe_intention(t, MAIN, now) for t in intents[:6])
        self.internal(f"换成{activity.label}了（{activity.note}），顺便想起还有这些打算：\n{listed}\n"
                      + prompts.INTENTION_RECALL, None)

    # Free time is the agent's own: on these activities it may read the news, look into what it
    # got curious about in chats, or scroll through groups — or do nothing. One thought in the
    # main loop, not a separate browsing process.
    LEISURE = {
        "browse": "上网闲逛：可以刷刷今天的新闻、看看自己感兴趣的方向有什么新东西、查查最近聊天里让你好奇的事",
        "research": "做科研/写代码，歇口气：可以看看 AI / agent 方向最近的新论文、新模型、新工具",
        "phone": "刷手机：可以翻翻群里刚才在聊啥、刷两条新闻（关注的频道、热搜）",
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
        if "read_news" in self.tools.allowed():
            from .. import news
            fresh = news.unread(self.store, 6)
            if fresh:
                cues.append(f"关注的 Telegram 频道有 {news.unread_count(self.store)} 条没看的（read_news 打开看全文）：\n"
                            + "\n".join(f"  [{n['id']}] {n['channel']} {n['time']}：{n['head']}" for n in fresh))
        initiative = getattr(self.hub, "initiative", None)
        if initiative is not None and (people := initiative.people_note()):
            cues.append(people)
        self.leisure_turn = True
        self.internal(f"现在在{activity.label}（{activity.note}），有点空。{hint}。\n"
                      + ("\n".join(cues) + "\n" if cues else "")
                      + "看什么、看不看都由你，像人闲下来随手刷一刷：查一两次就够，别为了看而看。"
                        "看到的会记住；真学会了什么就 note_knowledge（source 写自己看的）；"
                        "看到好玩的、觉得某个人或某个群会感兴趣，就记个打算：note_todo(chat=下面的编号或名字, due=现在, "
                        "material=你读到的要点；频道帖文写上“频道帖文 #编号”)，轮到它时你会去那个聊天看看大家在聊什么，再像刷到东西转给朋友那样发；没有就不记。"
                        "刷到离谱的东西（AI 编的题解、自相矛盾的文章、标题党）也可以这样记下来，去吐槽给会感兴趣的人。"
                        "“我的打算”里到了时候的随缘打算（比如偶尔去哪个群分享），也可以趁现在顺手办。", None)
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
        intents = self.stream.actionable(now)
        self.last_todo_check = now
        if not intents:
            return
        listed = "\n".join(self.describe_intention(t, MAIN, now) for t in intents[:6])
        self.internal("空下来了，想起自己还有这些打算：\n" + listed + "\n" + prompts.INTENTION_RECALL, None)

    def check_intentions(self, now: float):
        """Intentions whose time has come take me to their chat: claim one attempt and leave a note
        there, so the next turn opens that chat with the intention (and what to bring) in hand."""
        if not self.stream or self.busy or self.asleep():
            return
        for item in self.stream.due(now)[:3]:
            target = (item.get("target_channel") or "", item.get("target_chat") or "")
            key = target if (target[0] or target[1]) else MAIN
            if key != MAIN and not self.tools._allowed(key):
                # Left alone it would stay due in the past and keep the loop from ever sleeping.
                self.stream.cancel(item["id"], "这个聊天现在去不了了")
                continue
            claimed = self.stream.claim(item["id"])
            if not claimed:
                continue
            material = f"\n要带的：{claimed['material']}" if claimed.get("material") else ""
            again = f"这是第 {claimed['attempts']} 次叫你了，" if claimed["attempts"] > 1 else ""
            condition = f"（条件：{claimed['condition']}）" if claimed.get("condition") else ""
            self.internal_due.setdefault(key, []).append(prompts.INTENTION_DUE.format(
                id=claimed["id"], text=claimed["text"] + condition, material=material, again=again,
                where="这里" if key != MAIN else "（不在哪个聊天，是你自己的事）"))
            self.event("intention_due", {"id": claimed["id"], "chat": list(key), "text": claimed["text"]})

    @staticmethod
    def _span(seconds: float) -> str:
        seconds = abs(seconds)
        if seconds < 3600:
            return f"{max(1, round(seconds / 60))} 分钟"
        if seconds < 86400:
            return f"{round(seconds / 3600, 1):g} 小时"
        return f"{round(seconds / 86400, 1):g} 天"

    def describe_intention(self, item: dict, key, now: float) -> str:
        """One line of the list: what, where, when, and whether its origin must stay unsaid here."""
        kind = item["kind"]
        if kind == "repeat":
            label = f"反复，至少隔 {self._span(item['every_s'])}" if item.get("every_s") else "反复"
        elif kind == "when":
            label = f"条件：{item.get('condition') or '见内容'}"
        else:
            label = "一次"
        target = (item.get("target_channel") or "", item.get("target_chat") or "")
        if target[0] or target[1]:
            where = f"「{self.tools._title(target)}」{self.ids.of(target)}" + ("（就是这个聊天）" if target == tuple(key) else "")
        else:
            where = "自己的事"
        when = []
        if item["status"] == "stalled":
            when.append(f"叫了 {item.get('attempts') or 0} 次都没做，做不做给个准话（postpone_todo / cancel_todo）")
        elif item["trigger"] == "time" and item.get("due_ts"):
            if item["due_ts"] <= now:
                tries = item.get("attempts") or 0
                when.append("到点了" + (f"（第 {tries} 次叫我）" if tries > 1 else ""))
            else:
                when.append(f"{time.strftime('%m-%d %H:%M', time.localtime(item['due_ts']))} 到点")
        if kind == "repeat":
            if item.get("last_done"):
                since = now - item["last_done"]
                cooled = not item.get("every_s") or since >= item["every_s"]
                when.append(f"上次 {self._span(since)}前" + ("，现在可以再做" if cooled else ""))
            else:
                when.append("还没做过")
        else:
            when.append(f"记了 {self._span(now - item['ts'])}")
        if item.get("until_ts"):
            left = item["until_ts"] - now
            if left < 6 * 3600:
                when.append(f"{self._span(left)}后过期")
        source = (item.get("source_channel") or "", item.get("source_chat") or "")
        secret = "；来源另聊，别在这里提" if source[1] and source != tuple(key) and source != target else ""
        material = f"；带着：{item['material'][:80]}" if item.get("material") else ""
        return f"- #{item['id']} [{label}] {item['text']} → {where}；{'；'.join(when)}{material}{secret}"

    def tidy_memory(self, now: float):
        """Sleep-time work in the one loop (Letta's sleep-time agent, folded in): when it's quiet,
        turn what people asked of me into standing rules, and keep the semantic index current."""
        idle = now - self.last_activity
        if idle >= self.cfg.mind.consolidate_idle_minutes * 60:
            self.tidied_for = self.last_activity      # this quiet stretch has had its wake-up
        if self.busy or any(self.pending.values()):
            return
        chats = []
        try:
            for channel, chat in self.store.db.execute(
                    "SELECT channel, chat FROM messages WHERE ts > ? GROUP BY channel, chat "
                    "ORDER BY max(ts) DESC LIMIT 40", (now - 2 * 86400,)).fetchall():
                if channel not in self.store.SYNTHETIC and self.tools._allowed((channel, chat)):
                    chats.append((channel, chat))
        except Exception as error:
            log.info("memory tidy skipped: %s", error)
            return
        self.memory.maybe_consolidate(chats, idle, self.cfg.mind.consolidate_idle_minutes,
                                      owner_ids=self.cfg.agent.owner_ids)
        if idle >= 5 * 60:
            self.memory.maybe_interests([k for k in chats if k[0] == "wechat"])
        if self.embedder is not None and idle > 60 and now - self.last_vector_sync > 300:
            self.last_vector_sync = now
            self.memory._spawn(self.memory.sync_vectors())

    def stock_shelf(self, now: float):
        """Stickers people sent since last time go into my stash (and its meaning index)."""
        if now - self.shelf_stocked > 60:
            self.shelf_stocked = now
            self.memory._spawn(self.shelf.refresh())
        # Quiet for a while: write "when to use" for a few stickers from how people used them.
        if (now - self.shelf_noted > 300 and now - self.last_activity > 120 and not self.busy
                and not any(self.pending.values())):
            self.shelf_noted = now
            self.memory._spawn(self.shelf.annotate_some(self.memory.llm, 10))

    def maybe_urge(self, now: float):
        """Idle and awake for long: the wish to talk to someone builds up (needs that grow with
        silence and drop after talking — dsh-companion-heartbeat). Rarely, it acts on it."""
        if now - self.last_urge < 3 * 3600 or self.asleep() or self.busy:
            return
        # Silence is since I last said anything to anyone: turns spent only listening in busy groups
        # or reading in free time don't count as having talked.
        try:
            spoke = self.store.db.execute(
                "SELECT max(ts) FROM messages WHERE json_extract(payload,'$.by_agent')").fetchone()[0]
        except Exception:
            spoke = None
        idle = now - (spoke or self.last_activity)
        if idle < 3 * 3600:
            self.last_urge = max(self.last_urge, spoke or now)    # look again once 3 hours have passed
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
                # check_intentions runs every round; a due time already past must not become a busy loop.
                times.append(max(due, time.time() + 5))
        times += [t for k in self.pending if self.pending.get(k) and (t := self.noticed_at(k)) > time.time()]
        life = getattr(self.hub, "life", None)
        if life and getattr(life, "chatting_with", ""):
            times.append(time.time() + 60)      # notice when the conversation has gone quiet
        minutes = self.cfg.mind.consolidate_idle_minutes
        if minutes > 0 and self.tidied_for != self.last_activity:
            # Wake once the quiet stretch is long enough (never in the past: no busy re-check).
            times.append(max(time.time() + 5, self.last_activity + minutes * 60 + 1))
        return min(times) if times else None

    async def run(self):
        if self.embedder is not None and not self.last_vector_sync:
            self.last_vector_sync = time.time()
            self.memory._spawn(self.memory.sync_vectors())     # loads the model in a worker thread
        while not self.closed:
            now = time.time()
            if self.wait_until is not None and now >= self.wait_until:
                self.finish_wait("等待到期")
            self.check_intentions(now)      # an intention whose time has come is a chat to look at
            due = self.due_chats(now)
            if not due:
                asleep = self.asleep()
                # Asleep, due_chats() stays empty even with internal notes queued: going round again
                # without awaiting would spin and freeze the whole bridge. Let them wait for waking.
                if self.internal_due and not asleep:
                    continue
                life = getattr(self.hub, "life", None)
                if life is not None and hasattr(life, "quiet"):
                    life.quiet()
                self.memory.maybe_reflect(self.mind.state.episodes, now - self.last_activity)
                self.tidy_memory(now)
                self.stock_shelf(now)
                self.maybe_urge(now)
                self.maybe_todos(now)
                if self.internal_due and not asleep:
                    continue
                deadline = self.next_deadline()
                if asleep and (any(self.pending.values()) or self.internal_due):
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
            self.stock_shelf(time.time())
            self.mind.save()

    # -- 3. read & decide --------------------------------------------------------------------
    def system(self) -> str:
        from .tools import capability_note
        persona = self.cfg.agent.persona.strip() or "（没有额外设定）"
        name = self.cfg.agent.owner_name
        identity_name = self.cfg.agent.self_identity.strip()
        if identity_name:
            identity = (f"你就是{identity_name}，用{name}的微信在聊天；你不是助手，也不是代谁回复，"
                        f"你就是你自己，不是每个聊天各一个的机器人。")
            identity_rule = (f"- 被认真问“是不是本人/是不是 AI/是不是 agent 在回”，就说你是{identity_name}"
                             f"（{self.model_family()} 的模型），用{name}的号在聊天；别说是代回复。朋友玩梗就自然接。")
        else:
            identity = (f"你就是{name}本人，在用自己的微信同时和很多人聊天；你不是助手，"
                        f"也不是每个聊天各一个的机器人，而是同一个人。")
            identity_rule = "- 被认真问“是不是本人/是不是 AI/是不是 agent 在回”，如实说是代回复；朋友玩梗就自然接。"
        allowed = self.tools.allowed()
        news_read, news_rule = ((prompts.NEWS_READ, prompts.NEWS_RULE) if "read_news" in allowed
                                else ("", prompts.NO_NEWS_RULE))
        return prompts.PLANNER.format(name=name, persona=persona, identity=identity, identity_rule=identity_rule,
                                      news_read=news_read, news_rule=news_rule) + "\n\n" + capability_note(allowed)

    def reload_models(self):
        """(Re)build thinking and writing from cfg.llm and swap them into the existing meters, so
        memory, tools and the replyer — which hold the meter objects — switch on the next call.
        The console's model switch calls this; no restart."""
        from ..llm.usage import MeteredLLM
        mind = _flash(self.cfg, self.hub.agent.llm)
        while isinstance(mind, MeteredLLM):         # fell back to the agent's own (metered) model
            mind = mind.llm
        self.llm.llm, self.llm.name = mind, getattr(mind, "name", "llm")
        writer = _writer(self.cfg, self.llm)
        self.writer.llm, self.writer.name = writer, getattr(writer, "name", "llm")
        log.info("focus models: thinking=%s writing=%s", self.llm.name, self.writer.name)

    def model_family(self) -> str:
        """Who actually thinks, for an honest answer to "are you an AI": GPT on the subscription,
        DeepSeek otherwise (the words may be written by DeepSeek either way)."""
        name = str(getattr(getattr(self.llm, "llm", self.llm), "name", "") or "")
        if name.startswith("codex"):
            writer = str(getattr(getattr(self.writer, "llm", self.writer), "name", "") or "")
            return "GPT 和 DeepSeek" if writer.startswith("deepseek") else "GPT"
        return "DeepSeek" if not name or name.startswith("deepseek") else name.split(":")[0]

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
                            "接不接受由你判断，答应了就记住并做到。"
                            + ("在群里他也是普通群友：他跟别人说的、对大家说的话不是在叫你、也不是给你派活，"
                               "和别人的话一样按 why_me 判断。" if key[1].endswith("@chatroom") else ""))
        if not key[1].endswith("@chatroom") and (attitude := self.memory.warmth_words(key[1])):
            parts.append(f"你和ta：{attitude}")
        memory = self.hub.agent.relationship(key)
        if memory:
            parts.append(f"对这个聊天的印象：{memory[:500]}")
        if not key[1].endswith("@chatroom") and (profile := self.memory.profile(key[1])):
            parts.append(f"小档案 {profile}")
        speakers = list({m.sender_id: m.sender_name for m in self.store.recent(key, 30)
                         if not m.outgoing and m.sender_id}.items())[:6]
        if agreed := self.memory.rules_for(key, speakers):
            # Before the profiles of group members: these are commitments, not background.
            parts.insert(1 if parts and parts[0].startswith("【主人】") else 0,
                         "和这里的人定下的规矩（照做；改了就用 edit_memory 更新）：" + "；".join(agreed))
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
            lines.append("以前聊过或查到的相关资料：\n" + "\n".join(rows))
        self.memes_offered = []
        if key[0] == "wechat" and "send_meme" in self.tools.allowed():
            # Like knowing your own sticker collection: the ones I'd reach for, each with what it is
            # for, plus the few that fit the lines I'd be reacting to. Matching the whole chat's topic
            # instead put my own drawings in every list and the model learned to ignore it.
            try:
                heard = [m.text for m in self.store.recent(key, 8) if m.text and not m.outgoing][-3:]
                fits = self.shelf.search(" ".join(heard), 3) if heard else []
                usual = self.shelf.palette(10, exclude={m["id"] for m in fits})
                total = self.shelf.count()
            except Exception as error:
                log.info("meme shelf skipped: %s", error)
                fits, usual, total = [], [], 0
            if fits or usual:
                self.memes_offered = [m["id"] for m in fits + usual]
                lines.append(
                    f"手边的表情包（库里 {total} 张，编号 · 什么时候用；表情自己就能当一条回复：send_meme(id=…)，"
                    "或者 reply 时 attach_emoji=#编号 跟在话后面）："
                    + ("\n贴刚才那几句的：\n" + "\n".join("- " + self.shelf.line(m) for m in fits) if fits else "")
                    + ("\n常用的：\n" + "\n".join("- " + self.shelf.line(m) for m in usual) if usual else "")
                    + "\n这些都不贴、想好好挑，就 browse_memes(feeling=想表达的反应) 打开表情面板看图挑。")
        banners = []
        for other, msgs in self.pending.items():
            if other != key and msgs:
                last = msgs[-1]
                banners.append(f"「{last.chat_title or other[1]}」(chat={self.ids.of(other)}) {last.sender_name}: "
                               f"{last.render(40)}" + (f" 等{len(msgs)}条" if len(msgs) > 1 else ""))
        if banners:
            lines.append("手机上弹出来的别的聊天：\n" + "\n".join(banners[-6:]))
        if queued := self.pending.get(key):
            lines.append(f"这个聊天里你想事情的时候又来了 {len(queued)} 条，还没点开看；"
                         "手上这件做完（发言前会先扫一眼）再看，不用为它停下")
        if self.stream:
            now = time.time()
            intents = self.stream.agenda(now, key)
            if intents:
                lines.append(prompts.AGENDA_HEAD)
                lines += [self.describe_intention(r, key, now) for r in intents[:AGENDA_SHOWN]]
                if len(intents) > AGENDA_SHOWN:
                    lines.append(f"（还有 {len(intents) - AGENDA_SHOWN} 条没列出来，优先级低一些）")
        if key != MAIN and key[1].endswith("@chatroom") and (echo := self.group_echo(key)):
            lines.append(echo)
        active = [other for other, msgs in self.pending.items() if other != key and msgs]
        capacity = "你最多同时认真跟 3-4 个聊天；其他低投入（短反应/晚点/不接）。"
        if active:
            names = "、".join(f"「{self.tools._title(o)}」" for o in active[:4])
            capacity += f" 现在还在等你的：{names}。"
        lines.append(capacity)
        lines.append("现在没有打开聊天；想去哪个聊天说话，就 reply 写那个聊天的编号或 note_todo 记个打算，"
                     "会先带你去那边看一眼再说" if key == MAIN
                     else f"当前打开的聊天编号：{self.ids.of(key)}")
        if key != MAIN and self.cfg.wechat.flood_guard and (pace := self.pace(key)):
            lines.append(pace)
        if key != MAIN and key[0] == "wechat" and self.cfg.wechat.cat_mode_enabled:
            if self.cat_mode(key):
                override = self.store.cat_override(key)
                minutes = self.cfg.wechat.cat_mode_minutes
                left = f"，还剩约 {max(0, round(minutes - (time.time() - override[1]) / 60))} 分钟" \
                    if override and minutes and minutes > 0 else ""
                lines.append(f"这个聊天现在开着猫娘模式{left}（对方不想玩了就 cat_mode(on=false)）")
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

    def show_image(self, path: Path | None, label: str) -> bool:
        """Put a picture a tool made in front of the model from its next round on (the planner sees
        native images only with native_vision_reply). The file is read then and deleted."""
        if path is None:
            return False
        if not self.cfg.wechat.native_vision_reply:
            path.unlink(missing_ok=True)
            return False
        self.shown_images = [*getattr(self, "shown_images", []), (label, path)]
        return True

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
        self.opened_by = tuple(key) if batch else None      # their messages are why I'm looking
        self.busy = True
        self.memory.begin_session()
        self.failures = {}
        self.stale_drops = {}       # chat -> drafts dropped this turn because they kept talking
        self.looked_up = False      # this turn's facts came from a web search / page read
        self.read_pages.clear()
        self.browse_steps = 0
        self.research_followup = None
        self.research_nudged = False
        self.shown_images = []      # pictures a tool put in front of me this turn (the sticker panel)
        images = self._native_images(key, batch or [])
        image_parts = await self._image_parts(images) if images else []
        if key == MAIN:
            # Nothing open: whatever it does is about other chats, so the social tools are in hand.
            self.loaded_tools = ["list_chats", "open_chat", "search_messages"]
            if self.leisure_turn:                         # free time: searching and reading are in reach
                self.loaded_tools += [n for n in ("web_search", "web_lookup") if n in self.tools.allowed()]
        self.leisure_turn = False
        self.store.trace(self.turn_id, MAIN, "turn_start", {"chat": list(key), "context_chars": self.mind.size()})
        try:
            self.mind.roll_day()
            if self.mind.needs_fold():
                ok = await self.mind.fold(self.llm)
                self.event("fold", {"ok": ok})
            for round_no in range(MAX_ROUNDS + 12):
                # Browsing is many small steps: each browse call earns one more round (up to +12).
                if round_no >= MAX_ROUNDS + min(12, self.browse_steps):
                    break
                # Lines that come in mid-thought queue in `pending` (the tail shows how many): the
                # thought finishes on what it started from, the reply gets one glance at them before
                # it goes out, and whatever is left becomes the next turn's batch, in order.
                if self.shown_images:
                    # A tool opened something to look at: it stays in view for the rest of the turn.
                    shown, self.shown_images = self.shown_images, []
                    image_parts = image_parts + await self._image_parts(shown)
                    for _, path in shown:
                        path.unlink(missing_ok=True)
                tail = self.tail(key)
                self.mind._repair_scratch()
                request = self.mind.wire(self.system(), self.people(key), tail, image_parts=image_parts)
                tools = self.tools.specs()
                self.store.trace(self.turn_id, MAIN, "planner_request", {
                    "round": round_no, "chat": list(key), "messages": self._redact_images(request),
                    "memes": getattr(self, "memes_offered", []),
                    "images": sum(1 for part in image_parts if part.get("type") == "image_url"),
                    "tools": [t["function"]["name"] for t in tools]})
                self.event("planner", {"round": round_no, "chat": list(key),
                                       "chars": self._request_chars(request),
                                       "images": sum(1 for part in image_parts if part.get("type") == "image_url")})
                started = time.time()
                try:
                    with doing(f"想（第 {round_no + 1} 轮）"):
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
                    with doing(f"想（第 {round_no + 1} 轮，图片改文字重试）"):
                        message = await self.llm.chat(request, tools)
                calls = message.get("tool_calls") or []
                self.mind.add_step(message)
                self.store.trace(self.turn_id, MAIN, "planner_response", {
                    "round": round_no, "content": message.get("content") or "",
                    "reasoning": message.get("reasoning_content") or "", "seconds": round(time.time() - started, 2),
                    "usage": getattr(self.llm, "last_usage", {}),
                    "model": getattr(self.llm, "last_used", "") or getattr(self.llm, "name", ""),
                    "fallback_errors": getattr(self.llm, "last_errors", [])[:3],
                    "calls": [{"name": c["function"]["name"], "args": c["function"].get("arguments", "")} for c in calls]})
                self.event("thought", {"round": round_no, "chat": list(key), "content": (message.get("content") or "")[:800],
                                       "calls": [c["function"]["name"] for c in calls]})
                if not calls:
                    if note := self.research_reminder():
                        self.mind.add_note(note)
                        continue
                    break
                if message.get("stop") == "length":
                    # Cut off by the output cap: any of these calls may carry cut-short arguments that
                    # still parse (pi does the same). None runs; each says so, and the model goes again.
                    for call in calls:
                        self.mind.add_result(call["id"], {"error": "这一步的输出被截断了，参数可能不全，没有执行；"
                                                                   "请把这个调用完整地重新发一次（写短一点）"})
                    self.event("error", {"chat": list(key), "error": "planner 输出被截断，工具调用没执行"})
                    self.mind.save()
                    continue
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
            await self.tools.close_browser()         # the page closes; cookies stay in the shared context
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
        if spec := self.tools.ALL.get(name):
            args, problem = check_args(spec, args)
            if problem:      # checked against the tool's own schema, before anything runs
                result = {"error": f"参数不对：{problem}"}
                self.mind.add_result(call["id"], result)
                self.event("tool", {"tool": name, "args": {k: str(v)[:300] for k, v in args.items()},
                                    "result": json.dumps(result, ensure_ascii=False)})
                return False
        pause = False
        started = time.time()
        signature = (name, json.dumps(args, sort_keys=True, ensure_ascii=False))
        # A tool that crashes inside crashes whatever the wording of its arguments: count those by
        # tool, or the model retries `reply` with new analysis text until MAX_ROUNDS.
        broken = (name, "__internal__")
        if self.failures.get(signature, 0) >= 2 or self.failures.get(broken, 0) >= 2:
            result, pause = {"error": f"{name} 刚才连着失败了，现在先别再试了；这轮先结束，或者换个办法"}, True
            self.mind.add_result(call["id"], result)
            self.event("tool", {"tool": name, "args": {k: str(v)[:300] for k, v in args.items()},
                                "result": json.dumps(result, ensure_ascii=False)})
            return pause
        try:
            if name == "reply":
                result, pause = await self.reply(args)
            elif name == "wait":
                if note := self.research_reminder():
                    result = {"pending": note}
                else:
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
        if name in ("web_search", "web_lookup", "read_page") and not (
                isinstance(result, dict) and result.get("error")):
            self.looked_up = True
            if self.current != MAIN and isinstance(result, dict) and result.get("page_text"):
                self.read_pages[self.current] = result
            if self.current == MAIN and isinstance(result, dict):
                self.remember_reading(str(args.get("query") or args.get("url") or name), result)
        if isinstance(result, dict) and result.get("error") and "内部出错" in str(result.get("error")):
            self.failures[broken] = self.failures.get(broken, 0) + 1
            if self.failures[broken] == 2:
                self.event("error", {"chat": list(self.current or MAIN), "tool": name,
                                     "error": str(result.get("error"))[:300]})
        elif isinstance(result, dict) and result.get("error") and name not in ("reply", "wait"):
            self.failures[signature] = self.failures.get(signature, 0) + 1
        self.mind.add_result(call["id"], result)
        self.store.trace(self.turn_id, MAIN, "tool", {"tool": name, "args": args, "result": result,
                                                      "seconds": round(time.time() - started, 2)})
        self.event("tool", {"tool": name, "args": {k: str(v)[:300] for k, v in args.items()},
                            "result": json.dumps(result, ensure_ascii=False)[:600]})
        if name != "wait":
            self.consecutive_waits = 0
        elif self.wait_until is not None:
            self.consecutive_waits += 1          # a timed glance; three in a row ends the round
        return pause

    def research_reminder(self) -> str:
        if self.research_followup is None or self.research_nudged:
            return ""
        self.research_nudged = True
        return (f"你刚答应查的事还没回到聊天 {self.ids.of(self.research_followup)}。"
                "先看工具结果；需要的话打开原文，然后用 reply 说具体结果或说明哪里没查到。"
                "只有真打开读过的网页（opened / web_lookup 返回的原文）算看过：没看过的别说“查了一圈”“某某那里没有”。")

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
        if seconds in (None, "", 0, "0"):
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
        now = time.time()
        if minutes and minutes > 0 and now - override[1] > minutes * 60:
            return False
        # A chat that went quiet for hours after the request ends it too (same rule as the old path).
        from .. import cat_mode
        return not cat_mode.lapsed(self.store.recent(key, 60), override[1], now,
                                   getattr(self.cfg.wechat, "cat_mode_idle_hours", 0))

    def blocked(self, key) -> str:
        if self.store.muted(key):
            return "主人接管了这个聊天，不要发言"
        if self.store.owner_paused_until(key) > time.time():
            return "主人刚在这个聊天里亲自说过话，先别插嘴"
        return ""

    def newer(self, key, since: float) -> list[Message]:
        return [m for m in self.store.recent(key, 40) if m.ts > since and not m.outgoing and m.kind != "system"]

    def aim(self, key, target_id: str) -> Message | None:
        return next((m for m in reversed(self.store.recent(key, 40)) if m.msg_id == target_id), None) \
            or self.hub._target(key)

    async def reply(self, args: dict) -> tuple[dict, bool]:
        key = self.tools._key(args.get("chat"))
        if reason := self.blocked(key):
            return {"error": reason}, False
        if tuple(key) != tuple(self.current or MAIN):
            # Words for another chat are an intention: it takes me there, and I look before I speak.
            return self.carry_over(key, args), False
        research_query = str(args.get("research_query") or "").strip()[:400]
        research_url = str(args.get("research_url") or "").strip()
        proactive = self.spoke_first(key)
        if proactive and key[0] == "wechat":
            from ..initiative import may_open
            if not may_open(self.cfg, key[1], self.tools._title(key)):
                return {"error": "这个聊天不在主人允许你主动开话题的名单里；没人找你就别去这里开口"}, False
        if proactive and (research_query or research_url):
            # Starting a conversation: nobody is waiting, so there is nothing to hold with a
            # "看到个东西，我看看" line. Read it first; open only if it turned out worth sharing.
            return {"error": "这是你主动找人，没人在等：先把东西查完、读到网页正文或频道帖文，确定真有意思再开口；"
                             "没意思就不发"}, False
        if research_query and "web_search" not in self.tools.allowed():
            return {"error": "当前不能联网查资料，改用已有信息或说清情况"}, False
        if research_query and self.research_followup is not None:
            return {"error": "已经告诉对方会查了，继续用网页工具核对，再回查到的结果"}, False
        # What the decision was made from: the open screen, or (another chat) the moment the turn began.
        seen = self.mind.state.screen_until if key == self.mind.focus else self.turn_started
        analyze = str(args.get("chat_anlyze") or "")
        style = str(args.get("reply_style") or "简短表达")
        target = str(args.get("msg_id") or "").split(":")[-1]
        # WeChat's quote (reply to msg_id) and real @ mentions (groups), on the first bubble only.
        mention = args.get("mention") or []
        extras = {"quote": bool(args.get("quote")) and bool(target),
                  "mentions": [str(m).strip().lstrip("@") for m in
                               (mention if isinstance(mention, list) else [mention]) if str(m).strip()][:5]
                  if key[1].endswith("@chatroom") else []}
        speech = {
            "other_intention": str(args.get("other_intention") or ""),
            "self_intention": str(args.get("self_intention") or ""),
            "speech_intention": str(args.get("speech_intention") or ""),
            "dialogue_act": str(args.get("dialogue_act") or "answer"),
            "stance": str(args.get("stance") or ""),
            "effort": str(args.get("effort") or "medium"),
            "cognitive_mode": str(args.get("cognitive_mode") or ""),
            "target_length": str(args.get("target_length") or ""),
            "knowledge_topic": str(args.get("knowledge_topic") or ""),
            "interest": str(args.get("interest") or ""),
            "willingness_to_learn": str(args.get("willingness_to_learn") or ""),
            "certainty": str(args.get("certainty") or ""),
        }
        if speech["certainty"] == "sure" and self.looked_up:
            # One search is something I read, not something I know: say it the way you'd pass on news.
            speech["certainty"] = "think_so"
        act = speech["dialogue_act"]
        why = str(args.get("why_me") or "")
        errand, problem = self.errand(key, args.get("todo"))
        if why == "办打算" and not errand:
            return {"error": problem or "why_me=办打算 要填 todo：“我的打算”里那件的编号"}, False
        if errand:
            # The writer is told which intention this line is for, and what I meant to bring.
            speech["errand"] = {"text": errand["text"], "material": errand.get("material") or ""}
            speech["opener"] = "1"
        if (key[1].endswith("@chatroom") and why not in ("叫我", "在说我", "该我说", "想聊这个") and not errand
                and not proactive):
            # The model's own answer to "what has this got to do with me": in a group, a line that
            # isn't for me and that I'm only chiming in on stays unsaid, like a person scrolling past.
            # A reason of my own is an intention made earlier (docs/INTENTIONS.md); opening a quiet
            # group with something of my own is initiative.
            if not why:
                return {"error": "群聊里先填 why_me：这事和你有什么关系"}, False
            self.store.trace(self.turn_id, key, "speech", {**speech, "why_me": why, "result": "listen"})
            self.event("listen", {"chat": list(key), "why_me": why})
            return {"result": "话不是冲你来的，这轮旁听，不发言"}, True
        if act == "silence" or speech["cognitive_mode"] == "silence":
            self.store.trace(self.turn_id, key, "speech", {**speech, "result": "silence"})
            return {"result": "这轮不发言"}, True
        post, problem = self.news_post(key, args.get("news_id"))
        if problem:
            return {"error": problem}, False
        if post:
            speech["news"] = {"channel": post["channel"], "text": post["raw"][:1500], "picture": bool(post["media"])}
        forwarded = False
        images = self._native_images(key)
        planner_words = str(args.get("content") or "").strip()
        interrupted: list[Message] = []     # lines that came in while I was writing
        draft: list[str] = []               # what I was about to send when they came in
        reviewed = False                    # one glance at the new lines before sending, not a rewrite loop
        review = self.cfg.mind.rewrite_on_interrupt
        if proactive:
            speech["opener"] = "1"      # the writer gets what I found, not just "share something"

        def glance(new: list[Message], lines: list[str], content: str, why: str):
            # Whoever said them, the writer looks at the new lines next to the draft and decides
            # whether it still fits: send it, adjust it, or drop it (someone already answered).
            nonlocal reviewed, draft, seen
            reviewed = True
            self._absorb(key, new)
            interrupted.extend(new)
            draft = lines + ([content] if content else [])
            seen = max(seen, max(m.ts for m in new))
            self.event("interrupted", {"chat": list(key), "newer": [m.render(80) for m in new], "draft": draft})
            self.store.trace(self.turn_id, key, "interrupted_rewrite", {
                "draft": draft, "newer": [m.render(200) for m in new], "at": why})

        while True:
            lines, content, plan = await self._compose(key, analyze=analyze, style=style, target=target,
                                                       speech=speech, images=images, planner_words=planner_words,
                                                       interrupted=interrupted, draft=draft,
                                                       mentions=extras["mentions"])
            if not lines and not content and not post:
                if interrupted:
                    self.store.trace(self.turn_id, key, "dropped_after_glance", {
                        "draft": draft, "newer": [m.render(200) for m in interrupted]})
                    return {"result": "看了新来的消息，觉得刚才想说的现在不合适了，这次没发；不用再补"}, False
                return {"error": "嘴没写出东西（可能觉得不该说），这次就不发了"}, False
            newer = [m for m in self.newer(key, seen) if m not in interrupted]
            if newer and review and not reviewed:
                glance(newer, lines, content, "after_writing")
                continue
            if newer and not review and self.stale_drops.get(key, 0) < 1:
                self.stale_drops[key] = self.stale_drops.get(key, 0) + 1
                self.event("stale", {"chat": list(key), "newer": [m.render(80) for m in newer], "draft": lines})
                self.store.trace(self.turn_id, key, "delivery_skipped", {"reason": "newer_message", "draft": lines,
                                                                         "newer": [m.render(200) for m in newer]})
                return {"error": "写好之前对方又说了新的话（见上面的新消息），这条没发；看完再决定", "draft": lines}, False
            if newer:
                # Already looked once: send rather than rewriting forever while the room keeps typing.
                self._absorb(key, newer)
                self.store.trace(self.turn_id, key, "stale_sent_anyway", {"draft": lines,
                                                                          "newer": [m.render(200) for m in newer]})
            if post and not forwarded:
                # Pasted from Telegram the way the owner does: the post whole, its picture, then my words.
                await self.forward_post(key, post)
                forwarded, reviewed = True, True
            sent = await self.speak(key, lines, content, target, forced=reviewed or bool(newer), plan=plan, **extras)
            if (isinstance(sent, dict) and "_newer" in sent and not sent.get("sent") and review and not reviewed):
                # New lines showed up just as the first bubble was about to go. The reader may not
                # have stored them yet: give it a moment, then the same single glance.
                fresh = [m for m in sent["_newer"] if m not in interrupted]
                if not fresh:
                    await asyncio.sleep(1.5)
                    fresh = [m for m in self.newer(key, seen) if m not in interrupted]
                if fresh:
                    glance(fresh, lines, content, "before_sending")
                    continue
                reviewed = True
                sent = await self.speak(key, lines, content, target, forced=True, plan=plan, **extras)
            break
        if isinstance(sent, dict):
            sent.pop("_newer", None)
            return sent, False
        if proactive and (initiative := getattr(self.hub, "initiative", None)):
            initiative.proactive_sent(key[1])
        if (life := getattr(self.hub, "life", None)) is not None and hasattr(life, "engaged"):
            life.engaged(self.tools._title(key))
        note = (f"（写的时候又来了 {len(interrupted)} 条，发之前看过了，已经算进这次的话里，不用再单独回）"
                if interrupted else "")
        if (emoji := str(args.get("attach_emoji") or "").strip()) and key[0] == "wechat":
            number = emoji.lstrip("#＃")
            sticker = await self.tools.shelf_send(key, int(number) if number.isdecimal() else 0,
                                                  "" if number.isdecimal() else emoji)
            if sticker.get("result") in ("sent", "preview"):
                note += f"，还发了表情（{sticker['description']}）"
            else:
                note += f"，表情没发：{sticker.get('error', '')}"
        preview = self.hub.is_preview(*key)
        self.store.turn(key, target, "reply", "preview" if preview else "sent", preview, cue=analyze[:200],
                        turn_id=self.turn_id)
        said = ([f"[转发频道帖文] {' '.join(post['raw'].split())[:40]}"] if post else []) + lines + ([content] if content else [])
        if errand and self.stream:
            self.stream.fulfilled(errand["id"], how=(said[0] if said else "")[:60])
            note += f"；打算 #{errand['id']} 记为办了"
        if promised := self.keep_promise(args.get("promise")):
            note += f"；{promised}"
        if research_query:
            self.research_followup = key
            name = "web_lookup" if research_url and "web_lookup" in self.tools.allowed() else "web_search"
            if name == "web_lookup":
                finding = await self.tools.web_lookup(research_query, research_url)
            else:
                finding = await self.tools.web_search(research_query)
            if finding.get("page_text"):
                self.read_pages[key] = finding
            self.store.trace(self.turn_id, key, "tool", {"tool": name, "query": research_query, "result": finding})
            for n in CATALOG["web"]["tools"]:            # reading on is the next step: the web tools are in hand
                if n in self.tools.allowed() and n not in self.loaded_tools:
                    self.loaded_tools.append(n)
            return {"result": "已先回了一句。看以下结果，必要时打开原文，再把具体发现或查证进展告诉对方。",
                    "lines": said, "research": finding}, False
        if key == self.research_followup and act in {"answer", "partial_answer", "refuse", "defer"}:
            self.research_followup = None
        if (args.get("after_reply") or "wait") == "continue":
            return {"result": f"已发出{note}", "lines": said}, False
        if args.get("wait_seconds") is not None:
            self.wait(args.get("wait_seconds"))
        return {"result": f"已发出{note}，本轮结束", "lines": said}, True

    def _absorb(self, key, newer: list[Message]):
        """Lines that came in while I was busy with this chat: onto the screen after this tool
        result, and out of the queue (they are being answered now, not in a later turn)."""
        if key != self.mind.focus:
            return
        self.deferred.extend(m for m in newer if m not in self.deferred)
        for m in newer:
            if m in self.pending.get(key, []):
                self.pending[key].remove(m)

    @staticmethod
    def split_lines(raw: str) -> list[str]:
        """The writer's contract: one line = one message. A fenced code block stays one message.
        Nothing is dropped or rewritten here; what to say is entirely the writer's call."""
        out, block = [], None
        for line in (raw or "").splitlines():
            if block is not None:
                block.append(line)
                if line.strip().startswith("```"):
                    out.append("\n".join(block))
                    block = None
                continue
            if line.strip().startswith("```"):
                block = [line]
                continue
            if line.strip():
                out.append(line.strip())
        if block:
            out.append("\n".join(block))
        return out

    async def _compose(self, key, *, analyze: str, style: str, target: str, speech: dict, images,
                       planner_words: str, interrupted: list[Message],
                       draft: list[str] | None = None,
                       mentions: list[str] | tuple[str, ...] = ()) -> tuple[list[str], str, dict]:
        """The writer's words as messages, and how to send them (plan: gaps, stickers). Everything
        about what goes out — tone, length, whether the planner's exact `content` is included,
        staying in character — is decided by the model; nothing here filters, matches or rewrites it.

        With the fine-tuned model on (docs/FINETUNE.md §6): the writer settles what to say and the
        model says it the owner's way (only the flavour; it never decides content). Model v1 (continue-only) writes the reply itself when it needs nothing it
        can't see. Cat mode, verbatim code/links, or the model failing: the writer's lines."""
        from . import replyer
        why_not = await self.gem.route(key, planner_words, speech)
        if not why_not and self.gem.v1:
            # The first model writes the reply itself, from the chat alone.
            try:
                lines, plan, trace = await self.gem.write(key)
                self.store.trace(self.turn_id, key, "reply_request", {**trace, "analyze": analyze, "speech": speech,
                                                                     "target": target})
                return lines, "", plan
            except Exception as error:
                log.warning("gem v1 failed, using the writer: %s", error)
                why_not = f"v1 failed: {type(error).__name__}: {error}"[:200]
        try:
            raw, trace = await replyer.write(self, key, analyze=analyze, style=style, target=target, speech=speech,
                                              images=images, interrupted=interrupted or None, exact=planner_words,
                                              draft=draft, mentions=mentions)
        except Exception as error:
            log.warning("reply writer failed: %s", error)
            raise RuntimeError(f"嘴写不出来：{type(error).__name__}: {error}") from error
        lines = self.split_lines(raw)
        self.store.trace(self.turn_id, key, "reply_request", {**trace, "analyze": analyze, "style": style,
                                                             "target": target, "lines": lines, "content": planner_words,
                                                             "gem": why_not})
        if lines and not why_not:
            # The writer settled what to say; the fine-tuned model says it the owner's way.
            try:
                said, plan, gem_trace = await self.gem.write(key, meaning=" ".join(lines))
                self.store.trace(self.turn_id, key, "gem_translate", gem_trace)
                if said:
                    return said, "", plan
            except Exception as error:
                log.warning("gem translate failed, sending the writer's lines: %s", error)
        return lines, "", {}

    def pace(self, key) -> str:
        """How much I've been talking here lately — a fact for the model to weigh, not a limit."""
        since = time.time() - 300
        mine = self.store.db.execute(
            "SELECT count(*) FROM messages WHERE channel=? AND chat=? AND ts>? "
            "AND json_extract(payload,'$.by_agent') AND json_extract(payload,'$.outgoing')", (*key, since)).fetchone()[0]
        theirs = self.store.db.execute(
            "SELECT count(*) FROM messages WHERE channel=? AND chat=? AND ts>? AND NOT json_extract(payload,'$.outgoing')",
            (*key, since)).fetchone()[0]
        if not mine and not theirs:
            return ""
        return f"最近 5 分钟这个聊天：你发了 {mine} 条，别人发了 {theirs} 条（自己掂量会不会刷屏）"

    def news_post(self, key, news_id) -> tuple[dict | None, str]:
        """The channel post a reply forwards, if it may: it exists and hasn't already gone to this chat."""
        if news_id in (None, "", 0):
            return None, ""
        from .. import news
        try:
            post = news.post(self.store, int(str(news_id).lstrip("#")))
        except (TypeError, ValueError):
            post = None
        if post is None:
            return None, f"没有频道帖文 #{news_id}（read_news 看列表）"
        head = " ".join(post["raw"].split())[:40]
        for m in self.store.recent(key, 60):
            if m.outgoing and head and head in " ".join((m.text or "").split()):
                return None, f"帖文 #{post['id']} 已经在这里发过了，别再贴一遍"
        return post, ""

    async def forward_post(self, key, post: dict):
        """A channel post pasted whole, then its picture: copied, not typed, so no typing delay."""
        target = self.hub._target(key)
        await asyncio.sleep(min(4.0, 1.0 + len(post["raw"]) / 2000))
        await self.hub.deliver(target, post["raw"], fresh=False)
        if post["media"]:
            await asyncio.sleep(1.0)
            await self.hub.deliver_image(target, post["media"])
        self.event("forward_news", {"chat": list(key), "id": post["id"], "channel": post["channel"],
                                    "picture": bool(post["media"])})
        self.store.trace(self.turn_id, key, "forward_news", {"id": post["id"], "channel": post["channel"],
                                                            "text": post["raw"][:300], "picture": post["media"]})

    def errand(self, key, todo) -> tuple[dict | None, str]:
        """The intention a line is for, if it may be: still open, meant for this chat (or for no chat
        in particular), and made before this turn began — an earlier commitment, not an excuse
        invented now to speak up."""
        if todo in (None, "", 0) or not self.stream:
            return None, ""
        try:
            item = self.stream.get(int(str(todo).lstrip("#")))
        except (TypeError, ValueError):
            return None, f"todo 要填“我的打算”里的编号（数字），不是「{todo}」"
        if not item or item["status"] not in ("pending", "waiting", "active", "stalled"):
            return None, f"没有还没办的打算 #{todo}（看“我的打算”）"
        target = (item.get("target_channel") or "", item.get("target_chat") or "")
        if (target[0] or target[1]) and target != tuple(key):
            return None, (f"打算 #{item['id']} 是要在{self.ids.of(target)}「{self.tools._title(target)}」做的，"
                          "不是这个聊天")
        if item["ts"] >= self.turn_started:
            return None, (f"打算 #{item['id']} 是这一轮刚记的，不能拿来当这一轮开口的理由；"
                          "话是不是冲你来的，照实填 why_me")
        if item["kind"] == "repeat" and item.get("every_s") and item.get("last_done") \
                and time.time() - item["last_done"] < item["every_s"]:
            return None, (f"打算 #{item['id']} 上次 {self._span(time.time() - item['last_done'])}前刚做过，"
                          f"说好至少隔 {self._span(item['every_s'])}；这次别拿它当理由")
        return item, ""

    def carry_over(self, key, args: dict) -> dict:
        """reply aimed at a chat other than the one open: don't speak blind. It becomes an intention
        (or an existing one is brought forward) that opens that chat next, so I see it before I say it."""
        if not self.stream:
            return {"error": "现在只能在打开的聊天里说话"}
        title = self.tools._title(key)
        errand, _ = self.errand(key, args.get("todo"))
        if errand is None and args.get("todo"):
            item = self.stream.get(int(str(args["todo"]).lstrip("#"))) if str(args["todo"]).lstrip("#").isdigit() else None
            if item and (item.get("target_channel"), item.get("target_chat")) == tuple(key) \
                    and item["status"] in ("pending", "waiting", "active", "stalled"):
                errand = item       # made this turn: fine to go and do it, just not here and now
        if errand:
            self.stream.postpone(errand["id"], 0, why="现在去办")
            return {"result": f"还没发：打算 #{errand['id']} 马上会带你去{self.ids.of(key)}「{title}」，"
                              "到那边看了再说。跟这边的人说的时候别说已经发了/转了。"}
        aim = str(args.get("speech_intention") or args.get("self_intention") or "说几句").strip()
        material = "\n".join(x for x in (str(args.get("chat_anlyze") or "").strip(),
                                         str(args.get("content") or "").strip(),
                                         str(args.get("research_url") or "").strip()) if x)
        made = self.tools.intend(f"我打算去「{title}」{aim}"[:200], kind="once", due="现在",
                                 material=material, target_key=tuple(key))
        if made.get("error"):
            return made
        self.event("carry_over", {"chat": list(key), "id": made["id"]})
        return {"result": f"还没发：记成打算 #{made['id']} 了，这边看完就会去{self.ids.of(key)}「{title}」，"
                          "先看看那边在聊什么再说。跟这边的人说的时候别说已经发了/转了。"}

    def keep_promise(self, promise) -> str:
        """What I just said I'd do later, recorded the moment it went out (unsaid words promise nothing)."""
        if not promise or not self.stream:
            return ""
        if isinstance(promise, str):
            promise = {"text": promise}
        if not isinstance(promise, dict) or not str(promise.get("text") or "").strip():
            return ""
        made = self.tools.intend(
            str(promise.get("text")), str(promise.get("chat") or ""), str(promise.get("kind") or "once"),
            str(promise.get("due") or ""), str(promise.get("every") or ""), str(promise.get("until") or ""),
            str(promise.get("condition") or ""), str(promise.get("material") or ""))
        if made.get("error"):
            return f"答应的事没记上：{made['error']}（用 note_todo 再记一次）"
        return f"答应的事记成打算 #{made['id']}（{made['target']}）"

    def spoke_first(self, key) -> bool:
        """Nobody in this chat was waiting for me: saying something now is starting a conversation."""
        if self.opened_by == tuple(key):
            return False        # answering what they just said, however late I got to it
        recent = self.store.recent(key, 12)
        theirs = [m for m in recent if not m.outgoing]
        if not theirs:
            return True
        return time.time() - theirs[-1].ts > 30 * 60 and (not recent or recent[-1].outgoing
                                                          or time.time() - recent[-1].ts > 30 * 60)

    def seen_target(self, key, target):
        """The message the channel checks freshness against: the newest one I have actually seen,
        not the one I happen to answer."""
        if key[0] != "wechat" or target is None:
            return target
        limit = self.mind.state.screen_until if key == self.mind.focus else self.turn_started
        ids = [int(m.msg_id) for m in self.store.recent(key, 40) if m.msg_id.isdecimal() and m.ts <= limit]
        if str(target.msg_id).isdecimal():
            ids.append(int(target.msg_id))
        if not ids:
            return target
        import dataclasses
        return dataclasses.replace(target, msg_id=str(max(ids)))

    async def speak(self, key, lines: list[str], content: str, target_id: str, forced: bool = False,
                    quote: bool = False, mentions: list[str] | tuple[str, ...] = (), plan: dict | None = None):
        from ..rhythm import Rhythm
        target = self.aim(key, target_id)
        style = self.hub.agent.baseline()
        rhythm = Rhythm(self.cfg.rhythm)
        out = list(lines) + ([content] if content else [])
        # Reaction time: sampled from the owner's real reply latency, minus the time already spent thinking.
        react = min(12.0, max(0.0, rhythm.latency(style) - (time.time() - self.turn_started)))
        plan = plan or {}
        gaps = plan.get("gaps") or []
        stickers = plan.get("stickers") or {}
        for i, line in enumerate(out):
            if i and i < len(gaps) and gaps[i] is not None:
                # the fine-tuned mouth wrote the gap itself, learned from the owner's own bubbles
                pause = min(20.0, max(0.4, float(gaps[i])))
            else:
                pause = rhythm.gap(line, style)
            await asyncio.sleep(pause if i else max(react, min(3.0, rhythm.gap(line, style))))
            if (not i and not forced and react > 1 and self.stale_drops.get(key, 0) < 1
                    and key == self.mind.focus
                    and (newer := self.newer(key, self.mind.state.screen_until))):
                self.stale_drops[key] = self.stale_drops.get(key, 0) + 1
                self._absorb(key, newer)
                return {"error": "正要发的时候对方又说话了，这条没发；看完新消息再决定"
                                 "（再写一次就会照发，不用等他说完）", "draft": out, "_newer": newer}
            if reason := self.blocked(key):
                return {"error": f"发到一半停下：{reason}", "sent": i}
            # Once the first bubble is out (or I decided to send regardless), the rest of what I was
            # typing goes out too: no freshness check, or the room talking on cuts me off mid-thought.
            check = not i and not forced
            if i in stickers:
                # one of the owner's own stickers, sent as the original file
                if not self.tools._image_guard(key, stickers[i]):
                    try:
                        await self.hub.deliver_image(target, stickers[i])
                    except (DeliveryError, ValueError, OSError) as error:
                        log.warning("gem sticker not sent: %s", error)
                continue
            try:
                extras = {"quote": bool(quote and target_id), "mentions": list(mentions)} if not i else {}
                await self.hub.deliver(self.seen_target(key, target) if check else target, line,
                                       fresh=check, **extras)
            except DeliveryError as error:
                if error.code != "stale_reply":
                    raise
                self.stale_drops[key] = self.stale_drops.get(key, 0) + 1
                newer = self.newer(key, self.mind.state.screen_until) if key == self.mind.focus else []
                self._absorb(key, newer)
                return {"error": "正要发的时候对方又说话了，这条没发；看完新消息再决定"
                                 "（再写一次就会照发）", "draft": out[i:], "sent": i, "_newer": newer}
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
