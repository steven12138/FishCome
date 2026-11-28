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
import json
import logging
import time

log = logging.getLogger(__name__)

SUMMARIZE = """下面是一个人这段时间在微信上的思路流水：之前的摘要 + 更早的一批记录（听到/说了/做了/想了什么）。
把它们合成一段新的摘要，写成这个人自己的工作记忆：在和谁聊什么、聊到哪、情绪和关系上值得记住的、还没收尾的事。
不要逐条复述，不要编造，控制在 400 字以内，只输出摘要正文。"""

KINDS = {"heard": "听到", "said": "说", "did": "在做", "thought": "想", "owner": "本人亲自说"}


class Stream:
    # Intention fields added to the existing threads table; the old Todo rows keep working.
    THREAD_COLUMNS = (
        ("source_channel", "TEXT DEFAULT ''"), ("source_chat", "TEXT DEFAULT ''"),
        ("source_person", "TEXT DEFAULT ''"), ("source_name", "TEXT DEFAULT ''"),
        ("source_msg", "TEXT DEFAULT ''"),
        ("target_channel", "TEXT DEFAULT ''"), ("target_chat", "TEXT DEFAULT ''"),
        ("target_person", "TEXT DEFAULT ''"),
        ("kind", "TEXT DEFAULT 'one_shot'"), ("trigger", "TEXT DEFAULT 'manual'"),
        ("condition", "TEXT DEFAULT ''"), ("priority", "REAL DEFAULT 3"),
        ("status", "TEXT DEFAULT 'pending'"), ("due_ts", "REAL"), ("until_ts", "REAL"),
        ("attempts", "INTEGER DEFAULT 0"), ("last_attempt", "REAL"),
        ("privacy", "TEXT DEFAULT 'source'"), ("episode_ts", "REAL"),
    )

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
        self._migrate_threads()
        db.commit()

    def _migrate_threads(self):
        cols = {r[1] for r in self.store.db.execute("PRAGMA table_info(stream_threads)")}
        with self.store.db:
            for name, decl in self.THREAD_COLUMNS:
                if name not in cols:
                    self.store.db.execute(f"ALTER TABLE stream_threads ADD COLUMN {name} {decl}")
            self.store.db.execute(
                "CREATE INDEX IF NOT EXISTS stream_threads_open ON stream_threads(status, due_ts, target_chat)")
            self.store.db.execute(
                "UPDATE stream_threads SET status='done' WHERE done_ts IS NOT NULL AND status='pending'")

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

    THREAD_COLS = ("id, ts, title, text, done_ts, source_channel, source_chat, source_person, source_name, "
                   "source_msg, target_channel, target_chat, target_person, kind, trigger, condition, priority, "
                   "status, due_ts, until_ts, attempts, last_attempt, privacy, episode_ts")
    THREAD_KEYS = ("id", "ts", "title", "text", "done_ts", "source_channel", "source_chat", "source_person",
                   "source_name", "source_msg", "target_channel", "target_chat", "target_person", "kind",
                   "trigger", "condition", "priority", "status", "due_ts", "until_ts", "attempts",
                   "last_attempt", "privacy", "episode_ts")

    @classmethod
    def _thread(cls, row) -> dict:
        return dict(zip(cls.THREAD_KEYS, row))

    def intend(self, text: str, *, title: str = "", source_key: tuple = ("", ""), source_person: str = "",
               source_name: str = "", source_msg: str = "", target_key: tuple = ("", ""),
               target_person: str = "", kind: str = "one_shot", trigger: str = "manual",
               condition: str = "", priority: float = 3.0, due_ts: float | None = None,
               until_ts: float | None = None, privacy: str = "source") -> int:
        """The agent's own intention, not a copy of the request that caused it. It survives turns,
        chat switches and restarts; completed one-shot intentions stop appearing."""
        text = " ".join(str(text or "").split())[:300]
        if not text:
            return 0
        source_channel, source_chat = source_key or ("", "")
        target_channel, target_chat = target_key or ("", "")
        row = self.store.db.execute(
            "SELECT id FROM stream_threads WHERE status IN ('pending','waiting','active') AND text=? "
            "AND target_channel=? AND target_chat=? AND done_ts IS NULL LIMIT 1",
            (text, target_channel, target_chat)).fetchone()
        if row:
            return row[0]        # the same intention twice is still one intention
        with self.store.db:
            cur = self.store.db.execute(
                "INSERT INTO stream_threads (ts, title, text, source_channel, source_chat, source_person, "
                "source_name, source_msg, target_channel, target_chat, target_person, kind, trigger, condition, "
                "priority, status, due_ts, until_ts, privacy) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'pending', ?,?,?)",
                (time.time(), title or target_chat or source_chat, text, source_channel, source_chat,
                 source_person, source_name, source_msg, target_channel, target_chat, target_person,
                 kind, trigger, str(condition or ""), float(priority or 3), due_ts, until_ts, privacy))
        return cur.lastrowid

    def promise(self, title: str, text: str, source_key: tuple = ("", ""), target_key: tuple | None = None) -> int:
        """Backward-compatible Todo entry: a one-shot intention made in this chat."""
        return self.intend(text, title=title, source_key=source_key, target_key=target_key or source_key,
                           kind="one_shot", trigger="manual")

    def complete(self, thread_id: int, how: str = "", episode_ts: float | None = None) -> bool:
        row = self.store.db.execute(
            f"SELECT {self.THREAD_COLS} FROM stream_threads WHERE id=? AND status NOT IN ('done','cancelled')",
            (int(thread_id),)).fetchone()
        if not row:
            return False
        intention = self._thread(row)
        now = time.time()
        with self.store.db:
            self.store.db.execute(
                "UPDATE stream_threads SET status='done', done_ts=?, attempts=attempts+1, last_attempt=?, "
                "episode_ts=? WHERE id=?", (now, now, episode_ts or now, int(thread_id)))
        self.note("thought", intention["title"], f"办完了：{intention['text']}"
                  + (f"（{how[:60]}）" if how else ""))
        return True

    def resolve(self, thread_id: int, how: str = "") -> bool:
        return self.complete(thread_id, how)

    def get(self, thread_id: int) -> dict | None:
        row = self.store.db.execute(
            f"SELECT {self.THREAD_COLS} FROM stream_threads WHERE id=?", (int(thread_id),)).fetchone()
        return self._thread(row) if row else None

    def postpone(self, thread_id: int, seconds: float, why: str = "") -> float | None:
        row = self.store.db.execute(
            f"SELECT {self.THREAD_COLS} FROM stream_threads WHERE id=? AND status NOT IN ('done','cancelled')",
            (int(thread_id),)).fetchone()
        if not row:
            return None
        intention = self._thread(row)
        due = time.time() + max(0.0, float(seconds))
        with self.store.db:
            self.store.db.execute(
                "UPDATE stream_threads SET status='waiting', due_ts=?, attempts=attempts+1, last_attempt=? "
                "WHERE id=?", (due, time.time(), int(thread_id)))
        self.note("thought", intention["title"], f"打算晚点再做：{intention['text']}"
                  + (f"（{why[:60]}）" if why else ""))
        return due

    def cancel(self, thread_id: int, why: str = "") -> bool:
        row = self.store.db.execute(
            f"SELECT {self.THREAD_COLS} FROM stream_threads WHERE id=? AND status NOT IN ('done','cancelled')",
            (int(thread_id),)).fetchone()
        if not row:
            return False
        intention = self._thread(row)
        with self.store.db:
            self.store.db.execute("UPDATE stream_threads SET status='cancelled', done_ts=? WHERE id=?",
                                  (time.time(), int(thread_id)))
        self.note("thought", intention["title"], f"不做了：{intention['text']}"
                  + (f"（{why[:60]}）" if why else ""))
        return True

    def claim(self, thread_id: int, retry_after: float = 600) -> dict | None:
        """Mark one attempt in progress. If the turn fails, it becomes due again after `retry_after`
        seconds instead of firing every loop or every message (repeat-execution guard)."""
        row = self.store.db.execute(
            f"SELECT {self.THREAD_COLS} FROM stream_threads WHERE id=? AND status IN ('pending','waiting','active')",
            (int(thread_id),)).fetchone()
        if not row:
            return None
        now = time.time()
        with self.store.db:
            self.store.db.execute(
                "UPDATE stream_threads SET status='active', due_ts=?, attempts=attempts+1, last_attempt=? "
                "WHERE id=?", (now + max(30.0, float(retry_after)), now, int(thread_id)))
        return self._thread(row)

    @staticmethod
    def _condition_matches(condition: str, recent: list, target_person: str, current_person: str) -> bool:
        text = (condition or "").strip()
        if not text:
            return True
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return any(text in (m.text or "") for m in recent) if recent else False
        person = str(data.get("person") or "")
        contains = str(data.get("contains") or "")
        if person and not (person == current_person or any(
                person in (m.sender_id, m.sender_name) for m in recent)):
            return False
        if contains and not any(contains in (m.text or "") for m in recent):
            return False
        return True

    def relevant(self, now: float, *, key: tuple | None = None, person: str = "", event: str = "turn",
                 recent: list | None = None, idle: bool = False, include_proactive: bool = False,
                 limit: int = 12) -> list[dict]:
        """Structured retrieval: target chat/person, trigger, due time, condition — not embeddings.
        Another chat's intention is never returned for this chat; source stays internal."""
        key = tuple(key) if key else ("", "")
        current_person = person or (key[1] if key and not key[1].endswith("@chatroom") else "")
        recent = list(recent or [])
        rows = self.store.db.execute(
            f"SELECT {self.THREAD_COLS} FROM stream_threads WHERE status IN ('pending','waiting','active') "
            "AND done_ts IS NULL").fetchall()
        out = []
        for row in rows:
            intention = self._thread(row)
            if intention["until_ts"] and intention["until_ts"] <= now:
                continue
            target_key = (intention["target_channel"], intention["target_chat"])
            target_person = intention["target_person"] or ""
            source_key = (intention["source_channel"], intention["source_chat"])
            targeted = bool(target_key[0] or target_key[1] or target_person)
            if targeted:
                same_chat = bool(target_key[0] or target_key[1]) and target_key == key
                same_person = bool(target_person) and (
                    target_person == current_person
                    or any(target_person in (m.sender_id, m.sender_name) for m in recent))
                if not (same_chat or same_person):
                    continue
            elif intention["kind"] in ("long_term", "temporary"):
                if source_key != key:
                    continue        # a long-term rule stays with the chat/person it was made in
            elif not (idle or include_proactive or key == ("focus", "main")):
                continue
            trigger = intention["trigger"]
            if trigger == "time" and intention["due_ts"] and intention["due_ts"] > now and not idle:
                continue            # the scheduler wakes it at the right time
            if trigger == "event" or intention["kind"] == "conditional":
                if not self._condition_matches(intention["condition"], recent, target_person, current_person):
                    continue
            if trigger == "proactive" and not (idle or include_proactive or key == ("focus", "main")):
                continue
            out.append(intention)
        out.sort(key=lambda i: (-(float(i["priority"] or 3)), i["due_ts"] or float("inf"), i["ts"]))
        return out[:limit]

    def due(self, now: float) -> list[dict]:
        rows = self.store.db.execute(
            f"SELECT {self.THREAD_COLS} FROM stream_threads WHERE status IN ('pending','waiting','active') "
            "AND done_ts IS NULL AND due_ts IS NOT NULL AND due_ts <= ? "
            "AND (until_ts IS NULL OR until_ts > ?) ORDER BY priority DESC, due_ts", (now, now)).fetchall()
        return [self._thread(row) for row in rows]

    def next_due(self, now: float) -> float | None:
        row = self.store.db.execute(
            "SELECT min(due_ts) FROM stream_threads WHERE status IN ('pending','waiting','active') "
            "AND done_ts IS NULL AND due_ts IS NOT NULL AND (until_ts IS NULL OR until_ts > ?)",
            (now,)).fetchone()
        return row[0] if row else None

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
            f"SELECT {self.THREAD_COLS} FROM stream_threads WHERE status IN ('pending','waiting','active') "
            "AND done_ts IS NULL AND ts > ? ORDER BY ts", (time.time() - days * 86400,)).fetchall()
        out = []
        for row in rows:
            intention = self._thread(row)
            intention["since"] = time.strftime("%m-%d %H:%M", time.localtime(intention["ts"]))
            intention["chat"] = intention["title"]
            intention["todo"] = intention["text"]
            out.append(intention)
        return out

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
