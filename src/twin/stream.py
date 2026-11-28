"""One train of thought for the whole agent.

A person on WeChat is one mind that hops between chats, not a separate
assistant per conversation. The stream is that mind's working memory, shared
by every turn in every chat and kept across restarts:

- entries: what it heard (a private message, an @), said (anywhere), did
  (activities from the daily life loop) and thought (why it finished a turn);
- open threads: things it said it would do ("答应谭天扬去问🐢") until done;
- a rolling summary: older entries compressed so the context stays bounded
  (the MemGPT/Letta pattern: recent window + recursive summary + core notes).

Each turn gets `context()`; messages that arrive mid-turn are surfaced with
`since()` so the agent notices them, like a notification while typing.
"""

from __future__ import annotations

import asyncio
import logging
import time

log = logging.getLogger(__name__)

SUMMARIZE = """下面是一个人这段时间在微信上的思路流水：之前的摘要 + 更早的一批记录（听到/说了/做了/想了什么）。
把它们合成一段新的摘要，写成这个人自己的工作记忆：在和谁聊什么、聊到哪、情绪和关系上值得记住的、还没收尾的事。
不要逐条复述，不要编造，控制在 400 字以内，只输出摘要正文。"""

KINDS = {"heard": "听到", "said": "说", "did": "在做", "thought": "想", "owner": "本人亲自说"}


class Stream:
    def __init__(self, store, window_chars: int = 3500, summary_chars: int = 900):
        self.store = store
        self.window_chars = window_chars
        self.summary_chars = summary_chars
        self._compacting = False
        db = store.db
        db.execute("CREATE TABLE IF NOT EXISTS stream (id INTEGER PRIMARY KEY, ts REAL, kind TEXT, "
                   "channel TEXT, chat TEXT, title TEXT, text TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS stream_threads (id INTEGER PRIMARY KEY, ts REAL, title TEXT, "
                   "text TEXT, done_ts REAL)")
        db.execute("CREATE TABLE IF NOT EXISTS stream_state (k TEXT PRIMARY KEY, v TEXT)")
        db.commit()

    # -- writing ----------------------------------------------------------------
    def note(self, kind: str, title: str, text: str, key: tuple[str, str] = ("", ""), ts: float | None = None) -> int:
        text = " ".join((text or "").split())[:200]
        if not text:
            return 0
        last = self.store.db.execute("SELECT kind, title, text FROM stream ORDER BY id DESC LIMIT 1").fetchone()
        if last == (kind, title or "", text):
            return 0                       # the same line twice in a row is noise
        cur = self.store.db.execute(
            "INSERT INTO stream (ts, kind, channel, chat, title, text) VALUES (?,?,?,?,?,?)",
            (ts or time.time(), kind, key[0], key[1], title or "", text))
        self.store.db.commit()
        return cur.lastrowid

    def promise(self, title: str, text: str) -> int:
        text = " ".join((text or "").split())[:160]
        cur = self.store.db.execute("INSERT INTO stream_threads (ts, title, text) VALUES (?,?,?)",
                                    (time.time(), title or "", text))
        self.store.db.commit()
        self.note("thought", title, f"记下要做：{text}")
        return cur.lastrowid

    def resolve(self, thread_id: int, how: str = "") -> bool:
        row = self.store.db.execute("SELECT title, text FROM stream_threads WHERE id=? AND done_ts IS NULL",
                                    (int(thread_id),)).fetchone()
        if not row:
            return False
        self.store.db.execute("UPDATE stream_threads SET done_ts=? WHERE id=?", (time.time(), int(thread_id)))
        self.store.db.commit()
        self.note("thought", row[0], f"办完了：{row[1]}" + (f"（{how[:60]}）" if how else ""))
        return True

    def backfill(self, hours: float = 3) -> int:
        """First start: seed the stream from recent real activity (private chats and the agent's sends)."""
        if self.store.db.execute("SELECT 1 FROM stream LIMIT 1").fetchone():
            return 0
        rows = self.store.db.execute(
            "SELECT ts, channel, chat, payload FROM messages WHERE ts > ? AND channel='wechat' ORDER BY ts",
            (time.time() - hours * 3600,)).fetchall()
        import json as _json
        n = 0
        for ts, channel, chat, payload in rows:
            m = _json.loads(payload)
            title, text = m.get("chat_title") or chat, m.get("text") or ""
            if m.get("outgoing"):
                kind = "said" if m.get("by_agent") else "owner"
            elif not chat.endswith("@chatroom") or m.get("mentions_me"):
                kind = "heard"
                if chat.endswith("@chatroom"):
                    text = f"{m.get('sender_name') or '对方'}：{text}"
            else:
                continue
            if self.note(kind, title, text, (channel, chat), ts=ts):
                n += 1
        return n

    # -- reading ----------------------------------------------------------------
    def _line(self, ts, kind, title, text) -> str:
        where = f"「{title}」" if title else ""
        return f"{time.strftime('%H:%M', time.localtime(ts))} {KINDS.get(kind, kind)}{where}：{text}"

    def threads(self, days: float = 3) -> list[dict]:
        rows = self.store.db.execute(
            "SELECT id, ts, title, text FROM stream_threads WHERE done_ts IS NULL AND ts > ? ORDER BY ts",
            (time.time() - days * 86400,)).fetchall()
        return [{"id": i, "since": time.strftime("%m-%d %H:%M", time.localtime(ts)), "chat": t, "todo": x}
                for i, ts, t, x in rows]

    def _upto(self) -> int:
        row = self.store.db.execute("SELECT v FROM stream_state WHERE k='summary_upto'").fetchone()
        return int(row[0]) if row else 0

    def summary(self) -> str:
        row = self.store.db.execute("SELECT v FROM stream_state WHERE k='summary'").fetchone()
        return row[0] if row else ""

    def recent(self, chars: int | None = None) -> list[str]:
        """Newest entries after the summary, as many as fit in `chars` (oldest first)."""
        budget = chars or self.window_chars
        out, used = [], 0
        for ts, kind, title, text in self.store.db.execute(
                "SELECT ts, kind, title, text FROM stream WHERE id > ? ORDER BY id DESC LIMIT 400", (self._upto(),)):
            line = self._line(ts, kind, title, text)
            if used + len(line) > budget and out:
                break
            out.append(line)
            used += len(line)
        return list(reversed(out))

    def context(self) -> dict:
        return {"earlier_summary": self.summary(), "recent": self.recent(), "open_threads": self.threads()}

    def elsewhere(self, key: tuple[str, str]) -> list[str]:
        """The in-context entries that came from other chats: private background for a reply in `key`."""
        rows = self.store.db.execute(
            "SELECT ts, kind, title, text, channel, chat FROM stream WHERE id > ? AND kind IN ('heard','said','owner') "
            "ORDER BY id DESC LIMIT 400", (self._upto(),)).fetchall()
        out, used = [], 0
        for ts, kind, title, text, channel, chat in rows:
            used += len(text) + len(title) + 12
            if used > self.window_chars:
                break
            if (channel, chat) != tuple(key):
                out.append(self._line(ts, kind, title, text))
        return list(reversed(out))

    def since(self, ts: float, exclude: tuple[str, str] | None = None) -> list[str]:
        """What was heard elsewhere after `ts` (mid-turn notifications)."""
        rows = self.store.db.execute(
            "SELECT ts, kind, title, text, channel, chat FROM stream WHERE ts > ? AND kind='heard' ORDER BY id",
            (ts,)).fetchall()
        return [self._line(t, k, ti, x) for t, k, ti, x, c, ch in rows if (c, ch) != exclude]

    # -- context management ---------------------------------------------------------
    def needs_compaction(self) -> bool:
        total = self.store.db.execute(
            "SELECT coalesce(sum(length(text) + length(title) + 12), 0) FROM stream WHERE id > ?",
            (self._upto(),)).fetchone()[0]
        return total > 2 * self.window_chars

    async def compact(self, llm) -> bool:
        """Fold the entries that no longer fit the window into the rolling summary."""
        if self._compacting or not self.needs_compaction():
            return False
        self._compacting = True
        try:
            upto = self._upto()
            rows = self.store.db.execute(
                "SELECT id, ts, kind, title, text FROM stream WHERE id > ? ORDER BY id", (upto,)).fetchall()
            keep, used = 0, 0
            for row in reversed(rows):
                used += len(row[4]) + len(row[3]) + 12
                if used > self.window_chars:
                    break
                keep += 1
            old = rows[:len(rows) - keep]
            if not old:
                return False
            batch = "\n".join(self._line(ts, k, t, x) for _, ts, k, t, x in old)
            prompt = f"之前的摘要：\n{self.summary() or '（无）'}\n\n更早的记录：\n{batch}"
            text = (await asyncio.wait_for(llm.complete(SUMMARIZE, prompt), 60)).strip()[:self.summary_chars]
            if not text:
                return False
            db = self.store.db
            db.execute("INSERT OR REPLACE INTO stream_state (k, v) VALUES ('summary', ?)", (text,))
            db.execute("INSERT OR REPLACE INTO stream_state (k, v) VALUES ('summary_upto', ?)", (str(old[-1][0]),))
            db.commit()
            return True
        except Exception as error:
            log.info("stream compaction skipped (%s)", type(error).__name__)
            return False
        finally:
            self._compacting = False
