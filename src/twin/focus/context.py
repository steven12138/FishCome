"""The one context of the one person, made of modules that are swapped and compressed
separately — the way a mind keeps "who I am" fixed, swaps the chat in front of it,
remembers conclusions instead of whole web pages, and folds the day into gist.

Modules (rendered in this order, stable ones first so the prompt prefix stays cached):

1. identity  — persona; the planner's system prompt. Fixed.
2. people    — impressions of whoever is in the open chat. Swapped when focus changes.
3. facts     — conclusions from earlier look-ups / recall, chosen by relevance. Budgeted.
4. episodes  — what happened today across chats: a five-part summary (MaiBot's context
               compaction: topics / background / progress / pending / agreements, with chat
               sources) + newer episode notes. Folded when over budget.
5. screen    — the open chat, verbatim from the message store (the store is the source of
               truth; nothing is ever deleted there). Redrawn when focus changes.
6. scratch   — this session's thinking, tool calls, tool results and new lines as they
               arrive. At the end of a session it condenses into one episode note (+ facts)
               and is cleared — no extra model call.
7. tail      — now: clock, activity, open promises, banners from other chats. Per request.

Message rendering follows MaiBot (``HH:MM:SS[msg_id:…][speaker]content``).  GPL-3.0 for the
parts derived from MaiBot's Maisaka context code and prompts.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter
from dataclasses import asdict, dataclass, field

from ..events import Message
from ..smileys import annotate
from . import prompts

log = logging.getLogger(__name__)
Chat = tuple[str, str]


def _grams(text: str) -> Counter:
    s = "".join(text.split()).casefold()
    return Counter(s[i:i + 2] for i in range(len(s) - 1))


def speaker(m: Message, owner_name: str = "") -> str:
    if m.outgoing:
        return "我" if m.by_agent else "我（本人亲手发的）"
    return m.sender_name or m.sender_id or "对方"


def render_message(m: Message) -> str:
    stamp = time.strftime("%H:%M:%S", time.localtime(m.ts))
    quote = f"（回复 {annotate(m.quote[:160])}）" if m.quote else ""
    flag = "[@了我]" if m.mentions_me else ("[回复我]" if m.reply_to_me else "")
    return f"{stamp}[msg_id:{m.msg_id}][{speaker(m)}]{flag}{quote}{annotate(m.render(1200))}"


class ChatIds:
    """Short stable ids ("c1"…) for chats, so tools can name any chat."""

    def __init__(self, store):
        self.store = store
        with store.db:
            store.db.execute("CREATE TABLE IF NOT EXISTS focus_chats (cid TEXT PRIMARY KEY, channel TEXT, chat TEXT)")
        self.ids: dict[str, str] = {}
        self.keys: dict[str, Chat] = {}
        for cid, channel, chat in store.db.execute("SELECT cid, channel, chat FROM focus_chats"):
            self.ids[f"{channel}|{chat}"] = cid
            self.keys[cid] = (channel, chat)

    def of(self, key: Chat) -> str:
        name = f"{key[0]}|{key[1]}"
        if name not in self.ids:
            cid = f"c{len(self.ids) + 1}"
            self.ids[name] = cid
            self.keys[cid] = tuple(key)
            with self.store.db:
                self.store.db.execute("INSERT OR REPLACE INTO focus_chats VALUES (?,?,?)", (cid, *key))
        return self.ids[name]

    def key(self, chat: str | None) -> Chat | None:
        if not chat:
            return None
        return self.keys.get(str(chat).strip().removeprefix("chat="))


@dataclass
class Episode:
    ts: float
    chat: str          # chat title (or "自己")
    text: str
    private: bool = False   # from a private chat: background only, not to be repeated elsewhere


@dataclass
class Fact:
    ts: float
    topic: str
    conclusion: str
    source: str = ""


@dataclass
class MindState:
    summary: dict = field(default_factory=dict)            # five-part folded memory
    episodes: list[Episode] = field(default_factory=list)
    facts: list[Fact] = field(default_factory=list)
    focus: list = field(default_factory=list)             # [channel, chat] of the open chat
    screen_until: float = 0.0                              # newest message ts rendered on the screen
    scratch: list[dict] = field(default_factory=list)     # wire messages of the current session


def identity_note(cfg) -> str:
    """Who "我" is, for anything that writes about me (summary, profiles)."""
    a = cfg.agent
    owner = "、".join(dict.fromkeys(x for x in [a.owner_name, *a.owner_names] if x)) or "主人"
    if a.self_identity.strip():
        return (f"“我”是{a.self_identity}，用{a.owner_name}的第二个微信号聊天的 AI 角色；主人{a.owner_name}本人是"
                f"聊天里的另一个人（显示为{owner}）。")
    return f"“我”就是这个号的主人（{owner}）本人。"


def day_of(ts: float) -> str:
    """The day a moment belongs to; the night up to 5am still counts as the evening before."""
    return time.strftime("%Y-%m-%d", time.localtime(ts - 5 * 3600))


# Steps that are reading or navigating, not something that happened (new memory: no episode line).
LOOKING = {"wait", "discover_tools", "chat_history", "recall", "list_chats", "open_chat", "search_messages",
           "browse_memes", "browse", "pip_install", "python_reset"}


class MindContext:
    # Budgets per module (chars): each module has its own update / clear rule, see the module docstring.
    EPISODE_BUDGET = 6000      # episode notes before folding into the five-part summary
    FACT_BUDGET = 1800         # relevant facts shown
    RECALL_LIMIT = 6           # recalled memories shown (involuntary + cue)
    SCREEN_MESSAGES = 30
    SCREEN_MESSAGES_V2 = 120   # new memory: the screen fills by characters, not a fixed 30 lines
    SCREEN_CHARS = 7000
    HERE_CHARS = 1600          # new memory: what I did in this chat before
    ELSEWHERE_CHARS = 1600     # new memory: today's episodes in other chats

    def __init__(self, store, ids: ChatIds):
        self.store = store
        self.ids = ids
        with store.db:
            store.db.execute("CREATE TABLE IF NOT EXISTS focus_mind (id INTEGER PRIMARY KEY, payload TEXT)")
        self.state = MindState()
        self.screen_text = ""
        self.memory = None          # focus.memory.Memory, set by the loop
        self.cfg = None             # set by the loop; cfg.mind.memory_v2 picks the memory version
        self.here: list[str] = []         # new memory: my past in the open chat (fixed while it stays open)
        self.elsewhere: list[str] = []    # new memory: today elsewhere (same)
        self.recalled: list[str] = []   # what came to mind when this screen was opened
        self._facts_snapshot: list[Fact] | None = None   # fixed while one chat stays open; see relevant_facts
        self.load()

    @property
    def v2(self) -> bool:
        return bool(self.cfg is not None and getattr(self.cfg.mind, "memory_v2", False))

    # -- persistence --------------------------------------------------------------------
    def load(self):
        row = self.store.db.execute("SELECT payload FROM focus_mind WHERE id=1").fetchone()
        if not row:
            return
        try:
            data = json.loads(row[0])
            self.state = MindState(
                summary=data.get("summary") or {},
                episodes=[Episode(**e) for e in data.get("episodes", [])],
                facts=[Fact(**f) for f in data.get("facts", [])],
                focus=data.get("focus") or [], screen_until=float(data.get("screen_until") or 0),
                scratch=data.get("scratch") or [])
            self.screen_text = data.get("screen_text") or ""
            self._repair_scratch()
        except (ValueError, TypeError) as error:
            log.warning("mind context unreadable, starting fresh: %s", error)
            self.state = MindState()

    def save(self):
        payload = {**asdict(self.state), "screen_text": self.screen_text}
        with self.store.db:
            self.store.db.execute("INSERT OR REPLACE INTO focus_mind (id, payload) VALUES (1, ?)",
                                  (json.dumps(payload, ensure_ascii=False),))

    def _repair_scratch(self):
        """Every tool call must be followed directly by its results (a crash may leave one missing,
        or a note may have slipped in between): rebuild that order."""
        scratch = self.state.scratch
        results = {m.get("tool_call_id"): m for m in scratch if m.get("role") == "tool"}
        fixed, used = [], set()
        for m in scratch:
            if m.get("role") == "tool":
                continue
            fixed.append(m)
            if m.get("role") == "assistant" and m.get("tool_calls"):
                for call in m["tool_calls"]:
                    result = results.get(call["id"]) or {
                        "role": "tool", "tool_call_id": call["id"],
                        "content": json.dumps({"error": "被中断，没有结果"}, ensure_ascii=False)}
                    fixed.append(result)
                    used.add(call["id"])
        self.state.scratch = fixed

    # -- focus / screen -------------------------------------------------------------------
    @property
    def focus(self) -> Chat | None:
        return tuple(self.state.focus) if self.state.focus else None

    def open(self, key: Chat, new: list[Message]):
        """Look at a chat. Same chat: new lines go into scratch. Another chat: close the old
        session (condensed into an episode) and draw this chat's screen."""
        key = tuple(key)
        if self.focus == key and self.screen_text:
            fresh = [m for m in new if m.ts > self.state.screen_until]
            if fresh:
                self.add_lines(fresh)
            return
        if self.state.scratch:
            self.close_session()
        self._facts_snapshot = None
        self.state.focus = list(key)
        if key == ("focus", "main"):
            self.screen_text = "[屏幕] 你没打开哪个聊天，拿着手机在想事情。"
            self.state.screen_until = time.time()
            self.recalled = []
            self.my_past(key, [])
            return
        limit = self.SCREEN_MESSAGES_V2 if self.v2 else self.SCREEN_MESSAGES
        history = self.store.recent(key, limit)
        lines, used = [], 0
        for m in reversed(history):
            line = render_message(m)
            if used + len(line) > self.SCREEN_CHARS and lines:
                break
            lines.append(line)
            used += len(line)
        lines.reverse()
        last = history[-1] if history else None
        title = (last.chat_title if last else "") or key[1]
        kind = "群聊" if key[1].endswith("@chatroom") else "私聊"
        head = f"[屏幕] 你打开了「{title}」（{kind}，chat={self.ids.of(key)}），下面是屏幕上的消息："
        older = ("（更早的消息没显示，需要就用 chat_history 翻）\n"
                 if len(history) >= limit or len(lines) < len(history) else "")
        self.screen_text = head + "\n" + older + ("\n".join(lines) or "（还没有消息）")
        self.state.screen_until = last.ts if last else 0.0
        self.recall_for_screen(history)
        self.my_past(key, history)

    def screen_people(self, history: list[Message]) -> list[str]:
        """Display names of the people on screen."""
        return list(dict.fromkeys(m.sender_name for m in history if not m.outgoing and m.sender_name))

    def screen_ids(self, history: list[Message]) -> list[str]:
        """Stable ids of the people on screen (a private chat's id is the person's id)."""
        ids = [m.sender_id for m in history if not m.outgoing and m.sender_id]
        key = self.focus
        if key and not key[1].endswith("@chatroom") and key != ("focus", "main"):
            ids.append(key[1])
        return list(dict.fromkeys(ids))

    def scope_key(self) -> str:
        key = self.focus
        return "" if not key or key == ("focus", "main") else f"{key[0]}|{key[1]}"

    def recall_for_screen(self, history: list[Message]):
        """What comes to mind by itself on seeing this chat (older than what is already in view)."""
        self.recalled = []
        if self.memory is None:
            return
        shown_from = min((e.ts for e in self.state.episodes[-40:]), default=time.time())
        try:
            self.recalled = self.memory.involuntary(self.screen_text, self.screen_ids(history), shown_from,
                                                    scope_key=self.scope_key(), curated=self.v2)
        except Exception as error:
            log.info("involuntary recall failed: %s", error)

    @staticmethod
    def _legacy(text: str) -> str:
        """An episode written before the new memory: the session log as it was (analysis, tool JSON,
        "想说但没发"). Keep what was said and which tools ran; the rest was never an event."""
        kept = []
        for seg in text.split("；"):
            seg = seg.strip()
            if seg.startswith("说了："):
                kept.append(seg)
            elif (m := re.match(r"([a-z_]+)\((.+)\) → ", seg)) and m.group(1) not in LOOKING:
                kept.append(f"{m.group(1)}（{m.group(2)}）")
        return "；".join(kept)

    def my_past(self, key: Chat, history: list[Message]):
        """New memory: what I did in this chat before, and today's episodes elsewhere — fixed while
        this chat stays open (a stable prefix). A private chat's episode shows elsewhere only where
        that same person is on screen too (reasonable isolation, not secrecy: they were there)."""
        self.here, self.elsewhere = [], []
        if not self.v2 or self.memory is None:
            return
        scope = self.scope_key()
        on_screen = set(self.screen_ids(history))
        db = self.memory.store.db

        def line(ts, chat, text, private, fmt):
            text = text if fmt == "v2" else self._legacy(text)
            if not text:
                return ""
            where = "" if chat is None else f"在「{chat}」{'（私聊）' if private else ''}："
            return f"- {time.strftime('%m-%d %H:%M', time.localtime(ts))} {where}{text}"

        if scope:
            out, used = [], 0
            for ts, text, fmt in db.execute(
                    "SELECT ts, text, COALESCE(fmt,'') FROM focus_memory WHERE kind='episode' AND chat_key=? "
                    "ORDER BY ts DESC LIMIT 40", (scope,)):
                if (item := line(ts, None, text, False, fmt)):
                    used += len(item)
                    if used > self.HERE_CHARS and out:
                        break
                    out.append(item)
            self.here = out[::-1]
        out, used = [], 0
        for ts, chat, text, private, ids, chat_key, fmt in db.execute(
                "SELECT ts, chat, text, private, person_ids, chat_key, COALESCE(fmt,'') FROM focus_memory "
                "WHERE kind='episode' AND ts > ? ORDER BY ts DESC LIMIT 80", (time.time() - 12 * 3600,)):
            if scope and chat_key == scope:
                continue
            if private and scope:
                try:
                    people = set(json.loads(ids or "[]"))
                except ValueError:
                    people = set()
                if not people & on_screen:
                    continue
            if (item := line(ts, chat, text, private, fmt)):
                used += len(item)
                if used > self.ELSEWHERE_CHARS and out:
                    break
                out.append(item)
        self.elsewhere = out[::-1]

    def add_lines(self, messages: list[Message]):
        """New lines on the open screen while thinking."""
        if not messages:
            return
        messages = sorted(messages, key=lambda m: m.ts)
        self.state.scratch.append({"role": "user", "content": "[新消息]\n" + "\n".join(render_message(m) for m in messages)})
        self.state.screen_until = max(self.state.screen_until, messages[-1].ts)

    def add_note(self, text: str):
        self.state.scratch.append({"role": "user", "content": text})

    def add_step(self, message: dict):
        out = {"role": "assistant", "content": message.get("content") or ""}
        if message.get("tool_calls"):
            out["tool_calls"] = message["tool_calls"]
        self.state.scratch.append(out)

    RESULT_CHARS = 6000

    def add_result(self, call_id: str, result):
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        if len(text) > self.RESULT_CHARS:
            # Head and tail, and say what's missing (pi's truncate.ts): a silent cut reads as the whole thing.
            head, tail = text[:self.RESULT_CHARS - 1200], text[-1000:]
            text = (f"{head}\n…（结果太长，中间截掉了 {len(text) - len(head) - len(tail)} 字，共 {len(text)} 字；"
                    f"要看中间的部分，换个更具体的查询或翻页再看）…\n{tail}")
        self.state.scratch.append({"role": "tool", "tool_call_id": call_id, "content": text})

    def add_episode(self, text: str, chat: str = "自己", private: bool = False, ts: float | None = None):
        """A completed intention leaves a small episode, so later recall can see it happened."""
        text = " ".join(str(text or "").split())[:400]
        if text:
            self.state.episodes.append(Episode(ts or time.time(), chat or "自己", text, private))

    # -- end of a session: scratch → episode + facts (rule-based, no model call) -----------
    def close_session(self, title: str | None = None):
        self._facts_snapshot = None       # a new session ranks facts fresh
        scratch = self.state.scratch
        if not scratch:
            return
        key = self.focus
        if title is None and key == ("focus", "main"):
            title = "自己"
        if title is None:
            last = self.store.recent(key, 1) if key else []
            title = (last[-1].chat_title if last else "") or (key[1] if key else "自己")
        v2 = self.v2
        thought = ""
        actions = []
        calls = {}
        for m in scratch:
            if m.get("role") == "assistant":
                if m.get("content"):
                    thought = m["content"]
                for c in m.get("tool_calls") or []:
                    calls[c["id"]] = c["function"]
            elif m.get("role") == "tool" and m.get("tool_call_id") in calls:
                fn = calls[m["tool_call_id"]]
                name = fn["name"]
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except json.JSONDecodeError:
                    args = {}
                try:
                    result = json.loads(m["content"])
                except json.JSONDecodeError:
                    result = m["content"]
                actions.append(self._did(name, args, result) if v2 else self._action_note(name, args, result))
                self._remember_fact(name, args, result)
        if v2:
            # Only what happened: what I said and did. My analysis was thinking, tool output was
            # reading, a session where nothing happened (looked, stayed quiet) leaves nothing.
            parts = ["；".join(a for a in actions if a)] if any(actions) else []
        else:
            parts = [p for p in [thought.strip()[:200], "；".join(a for a in actions if a)] if p]
        if parts:
            text = "；".join(parts)[:500]      # one session, one short note (tool output can be long)
            private = bool(key) and key != ("focus", "main") and not key[1].endswith("@chatroom")
            self.state.episodes.append(Episode(time.time(), title, text, private))
            if self.memory is not None and key is not None and key != ("focus", "main"):
                recent = self.store.recent(key, 30)
                self.memory.remember("episode", text, chat=title, people=self.screen_people(recent),
                                     person_ids=self.screen_ids(recent), chat_key=f"{key[0]}|{key[1]}",
                                     private=private, importance=self.memory.importance(text, actions),
                                     fmt="v2" if v2 else "")
            elif self.memory is not None:
                self.memory.remember("episode", text, chat="自己", importance=self.memory.importance(text, actions),
                                     fmt="v2" if v2 else "")
        self.state.scratch = []

    def _title_of_focus(self) -> str:
        key = self.focus
        if not key or key == ("focus", "main"):
            return "自己"
        last = self.store.recent(key, 1)
        return (last[-1].chat_title if last else "") or key[1]

    @staticmethod
    def _short(value, n: int = 120) -> str:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        return text if len(text) <= n else text[:n] + "…"

    on_promise = None     # kept for callers; promises are the agent's own note_todo now

    def _action_note(self, name: str, args: dict, result) -> str:
        error = isinstance(result, dict) and result.get("error")
        if name == "reply":
            lines = result.get("lines") if isinstance(result, dict) else None
            return f"说了：{' / '.join(lines)}" if lines else f"想说但没发（{self._short(error, 60)}）"
        if name == "wait":
            return ""
        if error:
            return f"{name} 失败：{self._short(error, 80)}"
        key_arg = args.get("query") or args.get("code") or args.get("concept") or args.get("text") or args.get("name") or ""
        return f"{name}({self._short(key_arg, 50)}) → {self._short(result, 120)}"

    def _did(self, name: str, args: dict, result) -> str:
        """New memory: one step as something that happened, or "" when it wasn't an event."""
        if name in LOOKING or (isinstance(result, dict) and result.get("error")):
            return ""
        r = result if isinstance(result, dict) else {}
        if name == "reply":
            lines = r.get("lines")
            return f"说了：{' / '.join(lines)}" if lines else ""
        if name in ("web_search", "web_lookup"):
            return f"查了「{self._short(args.get('query') or args.get('url') or '', 60)}」"
        if name == "send_meme":
            return f"发了表情（{self._short(r.get('description') or '', 40)}）" if r.get("result") == "sent" else ""
        if name == "draw_meme":
            return f"画了图：{self._short(args.get('concept') or '', 50)}"
        if name == "note_todo":
            return f"记了打算：{self._short(args.get('text') or '', 80)}"
        if name == "update_todo":
            verb = {"done": "办完了", "postpone": "推迟了", "cancel": "取消了"}.get(args.get("action"), "改了")
            return f"{verb}打算 #{args.get('id')}"
        if name == "note_rule":
            return f"{'删了' if args.get('action') == 'remove' else '记了'}规矩：{self._short(args.get('text') or '', 60)}"
        if name == "read_news":
            return f"看了频道帖子：{self._short(r.get('text') or '', 50)}"
        if name == "tell_owner":
            return f"告诉了主人：{self._short(args.get('reason') or '', 60)}"
        key_arg = args.get("text") or args.get("topic") or args.get("code") or args.get("concept") or ""
        return f"{name}（{self._short(key_arg, 50)}）" if key_arg else name

    def _remember_fact(self, name: str, args: dict, result):
        if not isinstance(result, dict) or result.get("error"):
            return
        if self.v2 and name in ("web_search", "web_lookup"):
            return      # a search engine's answer is something I read, not something I know
        if name == "web_search":
            self.add_fact(args.get("query", ""), result.get("answer", ""),
                          ", ".join(s.get("url", "") for s in result.get("sources", [])[:2]))
        elif name == "web_lookup":
            self.add_fact(args.get("query", ""), result.get("quote", ""), result.get("source", ""))
        elif name == "python" and result.get("output"):
            self.add_fact("跑代码：" + self._short(args.get("code", ""), 60), self._short(result["output"], 300), "python")

    def add_fact(self, topic: str, conclusion: str, source: str = ""):
        topic, conclusion = str(topic).strip(), str(conclusion).strip()
        if not topic or not conclusion:
            return
        self.state.facts = [f for f in self.state.facts if f.topic != topic]
        self.state.facts.append(Fact(time.time(), topic[:120], conclusion[:500], source[:200]))
        if self.memory is not None:
            self.memory.remember("fact", f"{topic[:120]}：{conclusion[:400]}", importance=4.0)
        while sum(len(f.topic) + len(f.conclusion) for f in self.state.facts) > self.FACT_BUDGET * 4:
            self.state.facts.pop(0)

    # -- rendering --------------------------------------------------------------------------
    def relevant_facts(self) -> list[Fact]:
        """Facts relevant to the open screen, fixed while this chat stays open.

        Re-ranking on every request would rewrite the memory message between tool rounds and
        between turns of one session, breaking the prompt prefix DeepSeek caches. Facts found by
        this session's own tools already sit in the scratch tool results, so the block can wait
        for the next session to include them.
        """
        if self._facts_snapshot is not None:
            return self._facts_snapshot
        # New memory: no facts block. Search answers and code output are things I read or ran,
        # kept for recall; what I concluded from them is in what I said (this chat's past).
        facts = [] if self.v2 else self.state.facts
        if not facts:
            self._facts_snapshot = []
            return self._facts_snapshot
        probe = _grams(self.screen_text[-2000:] + " ".join(m.get("content", "")[-400:] for m in self.state.scratch[-4:]))
        scored = sorted(((sum((probe & _grams(f.topic + f.conclusion)).values()), f) for f in facts),
                        key=lambda x: (x[0], x[1].ts), reverse=True)
        out, used = [], 0
        for score, fact in scored:
            if score < 3:
                break
            used += len(fact.topic) + len(fact.conclusion)
            if used > self.FACT_BUDGET:
                break
            out.append(fact)
        self._facts_snapshot = out
        return out

    def memory_block(self, people: str) -> str:
        """People + facts + what happened (modules 2–4) as one message."""
        parts = []
        if people:
            parts.append("[人物] " + people)
        facts = self.relevant_facts()
        if facts:
            parts.append("[之前查到/知道的]\n" + "\n".join(
                f"- {f.topic}：{f.conclusion}" + (f"（{f.source}）" if f.source else "") for f in facts))
        if self.memory is not None and (now := self.memory.self_now()):
            parts.append(f"[我最近的状况] {now}")
        if self.memory is not None and (traits := self.memory.traits()):
            parts.append("[我对自己慢慢有的认识（人设之上，经历里长出来的）]\n" + "\n".join(f"- {t}" for t in traits))
        if self.recalled:
            self.recalled = self.recalled[:self.RECALL_LIMIT]
            parts.append("[想起来的事（以前的，不一定和现在有关）]\n" + "\n".join(f"- {x}" for x in self.recalled))
        summary = self.state.summary
        labels = {"topics": "当前话题", "background": "关键背景", "progress": "进展与结论",
                  "pending": "未完事项", "agreements": "对话约定"}
        if self.v2:
            labels.pop("pending")
            folded = [f"{label}：" + "；".join(summary[k]) for k, label in labels.items() if summary.get(k)]
            if folded:
                parts.append("[今天较早的事（我自己的摘要，不是原话）]\n" + "\n".join(folded))
            if self.here:
                parts.append("[我之前在这个聊天里做过的]\n" + "\n".join(self.here))
            if self.elsewhere:
                parts.append("[今天别处的事]\n" + "\n".join(self.elsewhere))
            return "\n\n".join(parts) or "[记忆] （还没有）"
        folded = [f"{label}：" + "；".join(summary[k]) for k, label in labels.items() if summary.get(k)]
        if folded:
            parts.append("[较早的事（摘要，不是原话）]\n" + "\n".join(folded))
        if self.state.episodes:
            parts.append("[之前发生了什么]\n" + "\n".join(
                f"- {time.strftime('%H:%M', time.localtime(e.ts))} 在「{e.chat}」{'（私聊，别处别提）' if e.private else ''}：{e.text}"
                for e in self.state.episodes[-40:]))
        return "\n\n".join(parts) or "[记忆] （还没有）"

    def wire(self, system: str, people: str, tail: str, image_parts: list[dict] | None = None) -> list[dict]:
        """The request, stable modules first and the per-request tail last.

        DeepSeek caches exact prompt prefixes (its prefix unit is persisted at the end of the user
        input), so the memory/screen block must stay byte-identical across a turn's tool rounds.
        The tail (clock, banners, activity) changes every request: as its own last message it does
        not disturb the prefix; merged into the first user message it would break it on round one.

        Images ride on that last message as native content blocks: they are the volatile part, so
        the text prefix before them stays cacheable.
        """
        screen = self.screen_text or "[屏幕] 没有打开的聊天"
        if self.v2:
            # Memory and screen as separate messages: consecutive looks at one chat keep the memory
            # message identical, so it stays a cached prefix while the screen grows.
            out = [{"role": "system", "content": system},
                   {"role": "user", "content": self.memory_block(people)},
                   {"role": "user", "content": screen}]
        else:
            out = [{"role": "system", "content": system},
                   {"role": "user", "content": self.memory_block(people) + "\n\n" + screen}]
        base = len(out)
        for m in self.state.scratch:
            if out[-1]["role"] == "user" and m["role"] == "user":
                out[-1] = {"role": "user", "content": out[-1]["content"] + "\n\n" + m["content"]}
            else:
                out.append(dict(m))
        if image_parts:
            out.append({"role": "user", "content": [{"type": "text", "text": tail}, *image_parts]})
        elif out[-1]["role"] == "user" and len(out) > base:
            # A scratch line of this round: the tail rides along, and the next round rebuilds the
            # line from scratch unchanged, so everything before it is still a stable prefix.
            out[-1] = {"role": "user", "content": out[-1]["content"] + "\n\n" + tail}
        else:
            out.append({"role": "user", "content": tail})
        return out

    def size(self) -> int:
        return (len(self.screen_text) + sum(len(json.dumps(m, ensure_ascii=False)) for m in self.state.scratch)
                + sum(len(e.text) for e in self.state.episodes))

    # -- folding episodes (MaiBot context_compaction) ------------------------------------------
    def needs_fold(self) -> bool:
        return sum(len(e.text) + 20 for e in self.state.episodes) > self.EPISODE_BUDGET

    def _split(self):
        """Newest episodes kept as they are, by size (about half the budget, at most 12): the
        trigger is a size, so the cut must be one too — keeping "the last 12" whatever their length
        left nothing to fold while the budget stayed exceeded, and every turn reported a failure."""
        kept, used = [], 0
        for e in reversed(self.state.episodes):
            cost = len(e.text) + 20
            if kept and (used + cost > self.EPISODE_BUDGET // 2 or len(kept) >= 12):
                break
            kept.append(e)
            used += cost
        kept.reverse()
        return self.state.episodes[:len(self.state.episodes) - len(kept)], kept

    def roll_day(self):
        """New memory: a new day starts without yesterday's summary in view; it is kept as a diary
        entry (recall and "想起来的事" still find it)."""
        if not self.v2 or not self.state.summary:
            return
        day = self.state.summary.get("_day")
        if day == day_of(time.time()):
            return
        labels = {"topics": "话题", "background": "背景", "progress": "进展", "pending": "未完", "agreements": "约定"}
        text = "\n".join(f"{v}：" + "；".join(self.state.summary[k]) for k, v in labels.items()
                         if self.state.summary.get(k))
        if text and self.memory is not None:
            self.memory.remember("diary", f"（{day or '之前'}的经历摘要）\n{text}"[:3000], importance=6.0)
        self.state.summary = {}
        self.save()

    async def fold(self, llm) -> bool:
        old, new = self._split()
        if not old:
            return False
        # The summary is shown in every chat and has no "private" mark: private-chat episodes stay
        # out of it. They are already long-term memories (scoped recall), so dropping them from the
        # rolling view loses nothing and keeps one person's private talk from surfacing elsewhere.
        old = [e for e in old if not e.private]
        if not old:
            self.state.episodes = new
            return True
        material = [f"{time.strftime('%m-%d %H:%M', time.localtime(e.ts))} 在「{e.chat}」：{e.text}" for e in old]
        v2 = self.v2
        old_summary = {k: v for k, v in self.state.summary.items() if k != "_day"}
        prompt = json.dumps({"old_summary": old_summary, "material": material}, ensure_ascii=False)
        system = (prompts.COMPACTION_V2.replace("{who}", identity_note(self.cfg)) if v2 else prompts.COMPACTION)
        try:
            from ..llm.usage import doing
            with doing("把较早的经历折叠成摘要"):
                raw = await llm.complete(system, prompt)
            data = json.loads(raw.strip().removeprefix("```json").removesuffix("```").strip())
            if not isinstance(data, dict):
                raise ValueError("summary is not an object")
        except Exception as error:
            log.warning("mind fold failed: %s", error)
            return False
        fields = ("topics", "background", "progress", "agreements") if v2 else (
            "topics", "background", "progress", "pending", "agreements")
        self.state.summary = {k: [str(x) for x in data.get(k) or []][:12] for k in fields}
        if v2:
            self.state.summary["_day"] = day_of(time.time())
        self.state.episodes = new
        return True
