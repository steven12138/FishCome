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
    quote = f"（回复 {m.quote[:160]}）" if m.quote else ""
    flag = "[@了我]" if m.mentions_me else ("[回复我]" if m.reply_to_me else "")
    return f"{stamp}[msg_id:{m.msg_id}][{speaker(m)}]{flag}{quote}{m.render(1200)}"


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


class MindContext:
    # Budgets per module (chars): each module has its own update / clear rule, see the module docstring.
    EPISODE_BUDGET = 6000      # episode notes before folding into the five-part summary
    FACT_BUDGET = 1800         # relevant facts shown
    RECALL_LIMIT = 6           # recalled memories shown (involuntary + cue)
    SCREEN_MESSAGES = 30
    SCREEN_CHARS = 7000

    def __init__(self, store, ids: ChatIds):
        self.store = store
        self.ids = ids
        with store.db:
            store.db.execute("CREATE TABLE IF NOT EXISTS focus_mind (id INTEGER PRIMARY KEY, payload TEXT)")
        self.state = MindState()
        self.screen_text = ""
        self.memory = None          # focus.memory.Memory, set by the loop
        self.recalled: list[str] = []   # what came to mind when this screen was opened
        self._facts_snapshot: list[Fact] | None = None   # fixed while one chat stays open; see relevant_facts
        self.load()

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
            return
        history = self.store.recent(key, self.SCREEN_MESSAGES)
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
        older = "（更早的消息没显示，需要就用 chat_history 翻）\n" if len(history) >= self.SCREEN_MESSAGES else ""
        self.screen_text = head + "\n" + older + ("\n".join(lines) or "（还没有消息）")
        self.state.screen_until = last.ts if last else 0.0
        self.recall_for_screen(history)
        self.cue_recall(new or history[-6:])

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
                                                    scope_key=self.scope_key())
        except Exception as error:
            log.info("involuntary recall failed: %s", error)

    PAST = re.compile(r"上次|之前|以前|还记得|记得吗|那次|当时|前几天|昨天|上周|你说过|说好的|答应")

    def cue_recall(self, messages: list[Message]):
        """Someone brings up the past: think back on purpose (like hearing "remember when…")."""
        if self.memory is None:
            return
        texts = [m.render(300) for m in messages if not m.outgoing and self.PAST.search(m.text or "")]
        if not texts:
            return
        found = self.memory.search(" ".join(texts), self.screen_ids(messages), limit=4, scope_key=self.scope_key())
        found = [x for x in found if not x.endswith("别在这里说出来）")]   # by itself, only what belongs here
        for line in found:
            if line not in self.recalled:
                self.recalled.append(line)

    def add_lines(self, messages: list[Message]):
        """New lines on the open screen while thinking."""
        if not messages:
            return
        self.cue_recall(messages)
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

    def add_result(self, call_id: str, result):
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        self.state.scratch.append({"role": "tool", "tool_call_id": call_id, "content": text[:6000]})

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
                actions.append(self._action_note(name, args, result))
                self._remember_fact(name, args, result)
        parts = [p for p in [thought.strip()[:200], "；".join(a for a in actions if a)] if p]
        if parts:
            text = "；".join(parts)
            private = bool(key) and key != ("focus", "main") and not key[1].endswith("@chatroom")
            self.state.episodes.append(Episode(time.time(), title, text, private))
            if self.memory is not None and key is not None and key != ("focus", "main"):
                recent = self.store.recent(key, 30)
                self.memory.remember("episode", text, chat=title, people=self.screen_people(recent),
                                     person_ids=self.screen_ids(recent), chat_key=f"{key[0]}|{key[1]}",
                                     private=private, importance=self.memory.importance(text, actions))
            elif self.memory is not None:
                self.memory.remember("episode", text, chat="自己", importance=self.memory.importance(text, actions))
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

    SELF = re.compile(r"我(?:刚|在|正在|今天|明天|昨天|最近|这周|待会|等会|一会)|我(?:要去|去了|吃了|买了|睡|起床|醒|赶|考|写|做完)")

    PROMISE = re.compile(r"(?:晚点|待会|等会|回头|明天|改天|下次|之后|一会)(?:儿)?(?:再)?(?:发|给|告诉|跟|和|帮|问|看|提醒|找|弄|整)|我去(?:问|查|看|找)|记得(?:提醒|叫)我")
    on_promise = None     # callback(title, text) — set by the loop to note a todo

    def _remember_promises(self, lines: list[str], title: str):
        for line in lines:
            if self.PROMISE.search(line) and self.on_promise:
                self.on_promise(title, f"答应了「{title}」：{line}")

    def _remember_self(self, lines: list[str], title: str):
        """What I told someone about myself, so I say the same thing elsewhere."""
        if self.memory is None:
            return
        for line in lines:
            if self.SELF.search(line) and len(line) >= 4:
                self.memory.remember("self", f"跟「{title}」说过自己：{line}", chat=title, importance=4.5,
                                     chat_key=self.scope_key())

    def _action_note(self, name: str, args: dict, result) -> str:
        error = isinstance(result, dict) and result.get("error")
        if name == "reply":
            lines = result.get("lines") if isinstance(result, dict) else None
            if lines:
                self._remember_self(lines, self._title_of_focus())
                self._remember_promises(lines, self._title_of_focus())
            return f"说了：{' / '.join(lines)}" if lines else f"想说但没发（{self._short(error, 60)}）"
        if name == "wait":
            return ""
        if error:
            return f"{name} 失败：{self._short(error, 80)}"
        key_arg = args.get("query") or args.get("code") or args.get("concept") or args.get("text") or args.get("name") or ""
        return f"{name}({self._short(key_arg, 50)}) → {self._short(result, 120)}"

    def _remember_fact(self, name: str, args: dict, result):
        if not isinstance(result, dict) or result.get("error"):
            return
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
        if not self.state.facts:
            self._facts_snapshot = []
            return self._facts_snapshot
        probe = _grams(self.screen_text[-2000:] + " ".join(m.get("content", "")[-400:] for m in self.state.scratch[-4:]))
        scored = sorted(((sum((probe & _grams(f.topic + f.conclusion)).values()), f) for f in self.state.facts),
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
        out = [{"role": "system", "content": system},
               {"role": "user", "content": self.memory_block(people) + "\n\n" + (self.screen_text or "[屏幕] 没有打开的聊天")}]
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

    async def fold(self, llm) -> bool:
        keep = 12
        old, new = self.state.episodes[:-keep], self.state.episodes[-keep:]
        if not old:
            return False
        material = [f"{time.strftime('%m-%d %H:%M', time.localtime(e.ts))} 在「{e.chat}」：{e.text}" for e in old]
        prompt = json.dumps({"old_summary": self.state.summary, "material": material}, ensure_ascii=False)
        try:
            raw = await llm.complete(prompts.COMPACTION, prompt)
            data = json.loads(raw.strip().removeprefix("```json").removesuffix("```").strip())
            if not isinstance(data, dict):
                raise ValueError("summary is not an object")
        except Exception as error:
            log.warning("mind fold failed: %s", error)
            return False
        self.state.summary = {k: [str(x) for x in data.get(k) or []][:12]
                              for k in ("topics", "background", "progress", "pending", "agreements")}
        self.state.episodes = new
        return True
