"""Per-chat context, like the screen of the chat a person has open (after MaiBot's
Maisaka chat history and context compaction, GPL-3.0).

Each chat keeps its own append-only list of chat-completion messages: what was said
there (verbatim, MaiBot's ``HH:MM:SS[msg_id][speaker]`` lines), the agent's own
thinking in that chat and its tool results — so coming back to a chat continues
where it left off, and DeepSeek's prefix cache keeps hitting.  Other chats are not
in here verbatim; the loop adds their gist (working memory) and notifications as a
short tail per request.  Past the budget, the oldest part folds into MaiBot's
five-part summary (topics / background / progress / pending / agreements); the raw
messages stay in the store for ``chat_history``.  Chat ids ("c1"…) are shared by all
chats so tools can name any chat.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass, field

from ..events import Message
from . import prompts

log = logging.getLogger(__name__)
Chat = tuple[str, str]


@dataclass
class Entry:
    role: str                       # user | assistant | tool
    content: str = ""
    tool_calls: list | None = None
    tool_call_id: str = ""
    chats: list[str] = field(default_factory=list)   # chat ids this entry concerns
    ts: float = field(default_factory=time.time)
    kind: str = "messages"          # messages | planner | tool | internal | summary

    def size(self) -> int:
        return len(self.content) + len(json.dumps(self.tool_calls, ensure_ascii=False) if self.tool_calls else "")

    def wire(self) -> dict:
        out: dict = {"role": self.role, "content": self.content}
        if self.tool_calls:
            out["tool_calls"] = self.tool_calls
        if self.role == "tool":
            out["tool_call_id"] = self.tool_call_id
        return out


def speaker(m: Message, owner_name: str) -> str:
    if m.outgoing:
        return "我" if m.by_agent else "我（本人亲手发的）"
    return m.sender_name or m.sender_id or "对方"


def render_message(m: Message, chat_id: str, owner_name: str, *, with_chat: bool = True) -> str:
    """``HH:MM:SS[msg_id:…][说话人]「聊天」(chat=c1) 内容`` — MaiBot's speaker-prefix format."""
    stamp = time.strftime("%H:%M:%S", time.localtime(m.ts))
    where = f"「{m.chat_title or m.chat_id}」(chat={chat_id}) " if with_chat else ""
    quote = f"（回复 {m.quote[:160]}）" if m.quote else ""
    flags = []
    if m.mentions_me:
        flags.append("@了我")
    elif m.reply_to_me:
        flags.append("回复我")
    flag = f"[{'，'.join(flags)}]" if flags else ""
    return f"{stamp}[msg_id:{m.msg_id}][{speaker(m, owner_name)}]{flag}{where}{quote}{m.render(1200)}"


class ChatIds:
    """Short stable ids for chats, shared by every chat context (persisted)."""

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
        chat = str(chat).strip().removeprefix("chat=")
        return self.keys.get(chat)


class FocusContext:
    def __init__(self, store, owner_name: str, key: Chat, ids: ChatIds,
                 budget_chars: int = 24000, keep_chars: int = 9000):
        self.store = store
        self.owner_name = owner_name
        self.key = tuple(key)
        self.ids = ids
        self.scope = f"{key[0]}|{key[1]}"
        self.budget_chars, self.keep_chars = budget_chars, keep_chars
        self.entries: list[Entry] = []
        self.seen: float = 0.0                  # ts of the newest message of this chat put in context
        self._ensure_table()
        self.load()

    # -- persistence ------------------------------------------------------------
    def _ensure_table(self):
        with self.store.db:
            self.store.db.execute("CREATE TABLE IF NOT EXISTS focus_context (scope TEXT PRIMARY KEY, payload TEXT)")

    def load(self):
        row = self.store.db.execute("SELECT payload FROM focus_context WHERE scope=?", (self.scope,)).fetchone()
        if not row:
            return
        try:
            data = json.loads(row[0])
            self.entries = [Entry(**e) for e in data.get("entries", [])]
            self.seen = float(data.get("seen") or 0)
            self._repair()
        except (ValueError, TypeError) as error:
            log.warning("focus context unreadable, starting fresh: %s", error)
            self.entries = []

    def save(self):
        payload = json.dumps({"entries": [asdict(e) for e in self.entries], "seen": self.seen}, ensure_ascii=False)
        with self.store.db:
            self.store.db.execute("INSERT OR REPLACE INTO focus_context (scope, payload) VALUES (?, ?)",
                                  (self.scope, payload))

    def _repair(self):
        """Every assistant tool call must be followed by its tool result (an interrupted run may not be)."""
        fixed: list[Entry] = []
        for i, entry in enumerate(self.entries):
            fixed.append(entry)
            if entry.role == "assistant" and entry.tool_calls:
                answered = {e.tool_call_id for e in self.entries[i + 1:] if e.role == "tool"}
                for call in entry.tool_calls:
                    if call["id"] not in answered:
                        fixed.append(Entry("tool", json.dumps({"error": "被中断，没有结果"}, ensure_ascii=False),
                                           tool_call_id=call["id"], kind="tool"))
        self.entries = fixed

    # -- adding -----------------------------------------------------------------
    def add_messages(self, messages: list[Message]):
        """New lines on this chat's screen: one user entry, in time order."""
        messages = sorted((m for m in messages if m.key == self.key), key=lambda m: m.ts)
        if not messages:
            return
        cid = self.ids.of(self.key)
        lines = [render_message(m, cid, self.owner_name, with_chat=False) for m in messages]
        self.seen = max(self.seen, messages[-1].ts)
        self.entries.append(Entry("user", "\n".join(lines), chats=[cid], ts=messages[-1].ts))

    def add_internal(self, text: str, chats: list[str] | None = None):
        self.entries.append(Entry("user", text, chats=chats or [], kind="internal"))

    def add_step(self, message: dict, chats: list[str]):
        calls = message.get("tool_calls") or None
        self.entries.append(Entry("assistant", message.get("content") or "", tool_calls=calls, chats=chats,
                                  kind="planner"))

    def add_result(self, call_id: str, result, chats: list[str]):
        text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
        self.entries.append(Entry("tool", text[:6000], tool_call_id=call_id, chats=chats, kind="tool"))

    # -- reading ----------------------------------------------------------------
    def size(self) -> int:
        return sum(e.size() for e in self.entries)

    def wire(self) -> list[dict]:
        out = [e.wire() for e in self.entries]
        # Chat APIs want alternating turns; merge consecutive user entries.
        merged: list[dict] = []
        for m in out:
            if merged and m["role"] == "user" and merged[-1]["role"] == "user":
                merged[-1] = {"role": "user", "content": merged[-1]["content"] + "\n\n" + m["content"]}
            else:
                merged.append(m)
        return merged

    def header(self, cfg) -> str:
        """Which chat this is (the top bar of the screen)."""
        last = self.store.recent(self.key, 1)
        title = (last[-1].chat_title if last else "") or self.key[1]
        kind = "群聊" if self.key[1].endswith("@chatroom") else "私聊"
        notes = cfg.contacts.get(":".join(self.key), {}).get("notes", "")
        return f"你现在打开的是「{title}」（{kind}，chat={self.ids.of(self.key)}）{' · ' + notes if notes else ''}"

    # -- compaction (MaiBot context_compaction_focus) ------------------------------
    def needs_compaction(self) -> bool:
        return self.size() > self.budget_chars

    def split_for_compaction(self) -> tuple[list[Entry], list[Entry]]:
        """Oldest entries to fold, newest to keep; never split a tool call from its results."""
        kept, total = [], 0
        for entry in reversed(self.entries):
            total += entry.size()
            kept.append(entry)
            if total >= self.keep_chars and entry.role in ("user",) and entry.kind != "summary":
                break
        kept.reverse()
        old = self.entries[: len(self.entries) - len(kept)]
        return old, kept

    async def compact(self, llm) -> bool:
        old, kept = self.split_for_compaction()
        if not old:
            return False
        sources = {self.ids.of(self.key): self.key[1]}
        material = []
        for e in old:
            if e.role == "assistant" and e.tool_calls:
                material.append("[我调用了工具] " + "; ".join(
                    f"{c['function']['name']}({c['function'].get('arguments', '')[:300]})" for c in e.tool_calls))
            elif e.role == "assistant":
                if e.content:
                    material.append(f"[我的想法] {e.content[:400]}")
            elif e.role == "tool":
                material.append(f"[工具结果] {e.content[:600]}")
            else:
                material.append(e.content)
        prompt = json.dumps({"conversation_sources": sources, "material": material}, ensure_ascii=False)
        try:
            raw = await llm.complete(prompts.COMPACTION, prompt)
            data = json.loads(raw.strip().removeprefix("```json").removesuffix("```").strip())
            if not isinstance(data, dict):
                raise ValueError("summary is not an object")
        except Exception as error:   # keep the context as it was; try again next turn
            log.warning("focus compaction failed: %s", error)
            return False
        labels = {"topics": "当前话题", "background": "关键背景", "progress": "进展与结论",
                  "pending": "未完事项", "agreements": "对话约定"}
        lines = ["[较早内容的摘要，不是原话；需要原话用 chat_history 翻]"]
        for field_name, label in labels.items():
            items = [str(x) for x in data.get(field_name) or []]
            if items:
                lines.append(f"{label}：\n" + "\n".join(f"- {x}" for x in items))
        summary = Entry("user", "\n".join(lines), kind="summary",
                        chats=sorted({c for e in old for c in e.chats}))
        self.entries = [summary, *kept]
        self._repair()
        return True
