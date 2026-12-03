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


# Intentions (docs/INTENTIONS.md): what I mean to do in some chat, kept until it is done.
OPEN = ("pending", "waiting", "active", "stalled")     # not finished yet
DUE = ("pending", "waiting", "active")                 # may still be woken by the clock
KINDS_OF_INTENTION = ("once", "repeat", "when")
ONCE_LIFETIME = 86400.0     # a one-off with no deadline is stale after a day
RETRY_AFTER = 600.0         # woken but no verdict that turn: wake again after this
MAX_TRIES = 3               # woken this many times without a verdict: stop waking, ask for one


class Stream:
    # Intention fields added to the existing threads table; the old Todo rows keep working.
    THREAD_COLUMNS = (
        ("source_channel", "TEXT DEFAULT ''"), ("source_chat", "TEXT DEFAULT ''"),
        ("source_person", "TEXT DEFAULT ''"), ("source_name", "TEXT DEFAULT ''"),
        ("source_msg", "TEXT DEFAULT ''"),
        ("target_channel", "TEXT DEFAULT ''"), ("target_chat", "TEXT DEFAULT ''"),
        ("target_person", "TEXT DEFAULT ''"),
        ("kind", "TEXT DEFAULT 'once'"), ("trigger", "TEXT DEFAULT 'manual'"),
        ("condition", "TEXT DEFAULT ''"), ("priority", "REAL DEFAULT 3"),
        ("status", "TEXT DEFAULT 'pending'"), ("due_ts", "REAL"), ("until_ts", "REAL"),
        ("attempts", "INTEGER DEFAULT 0"), ("last_attempt", "REAL"),
        ("privacy", "TEXT DEFAULT 'source'"), ("episode_ts", "REAL"),
        ("material", "TEXT DEFAULT ''"), ("every_s", "REAL"), ("last_done", "REAL"),
        ("done_count", "INTEGER DEFAULT 0"),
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
            # The old kinds: long-term plans are things to do again and again; rules live in memory.
            db = self.store.db
            db.execute("UPDATE stream_threads SET kind='once' WHERE kind IN ('one_shot','temporary') OR kind IS NULL")
            db.execute("UPDATE stream_threads SET kind='repeat' WHERE kind='long_term'")
            db.execute("UPDATE stream_threads SET kind='when' WHERE kind='conditional'")
            db.execute("UPDATE stream_threads SET trigger=CASE WHEN due_ts IS NOT NULL THEN 'time' ELSE 'manual' END "
                       "WHERE trigger NOT IN ('time','manual') OR trigger IS NULL")
            db.execute("UPDATE stream_threads SET until_ts=coalesce(due_ts, ts) + ? WHERE kind='once' "
                       "AND until_ts IS NULL AND status IN ('pending','waiting','active','stalled')", (ONCE_LIFETIME,))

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
                   "status, due_ts, until_ts, attempts, last_attempt, privacy, episode_ts, material, every_s, "
                   "last_done, done_count")
    THREAD_KEYS = ("id", "ts", "title", "text", "done_ts", "source_channel", "source_chat", "source_person",
                   "source_name", "source_msg", "target_channel", "target_chat", "target_person", "kind",
                   "trigger", "condition", "priority", "status", "due_ts", "until_ts", "attempts",
                   "last_attempt", "privacy", "episode_ts", "material", "every_s", "last_done", "done_count")

    @classmethod
    def _thread(cls, row) -> dict:
        return dict(zip(cls.THREAD_KEYS, row))

    def intend(self, text: str, *, title: str = "", source_key: tuple = ("", ""), source_person: str = "",
               source_name: str = "", source_msg: str = "", target_key: tuple = ("", ""),
               target_person: str = "", kind: str = "once", trigger: str = "",
               condition: str = "", priority: float = 3.0, due_ts: float | None = None,
               until_ts: float | None = None, privacy: str = "source", material: str = "",
               every_s: float | None = None) -> int:
        """The agent's own intention, not a copy of the request that caused it. It survives turns,
        chat switches and restarts. `trigger` follows from `due_ts`: with a time it wakes me in the
        target chat, without one it waits on my list until I get round to it."""
        text = " ".join(str(text or "").split())[:300]
        if not text:
            return 0
        kind = {"one_shot": "once", "temporary": "once", "long_term": "repeat",
                "conditional": "when"}.get(kind, kind)
        if kind not in KINDS_OF_INTENTION:
            kind = "once"
        trigger = "time" if due_ts else "manual"
        if kind == "once" and until_ts is None:
            until_ts = (due_ts or time.time()) + ONCE_LIFETIME
        every_s = float(every_s) if every_s and kind == "repeat" else None
        material = str(material or "").strip()[:1500]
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
                "priority, status, due_ts, until_ts, privacy, material, every_s) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'pending', ?,?,?,?,?)",
                (time.time(), title or target_chat or source_chat, text, source_channel, source_chat,
                 source_person, source_name, source_msg, target_channel, target_chat, target_person,
                 kind, trigger, str(condition or ""), float(priority or 3), due_ts, until_ts, privacy,
                 material, every_s))
        return cur.lastrowid

    def promise(self, title: str, text: str, source_key: tuple = ("", ""), target_key: tuple | None = None) -> int:
        """Backward-compatible Todo entry: a one-shot intention made in this chat."""
        return self.intend(text, title=title, source_key=source_key, target_key=target_key or source_key,
                           kind="once")

    def complete(self, thread_id: int, how: str = "", episode_ts: float | None = None) -> bool:
        row = self.store.db.execute(
            f"SELECT {self.THREAD_COLS} FROM stream_threads WHERE id=? AND status IN ('pending','waiting','active','stalled')",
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

    def fulfilled(self, thread_id: int, how: str = "") -> bool:
        """It got done (a line that went out for it, or done_todo). A one-off or a conditional one is
        finished; a repeating one is recorded and stays, next due after its interval when it has a clock."""
        intention = self.get(thread_id)
        if not intention or intention["status"] not in OPEN:
            return False
        if intention["kind"] != "repeat":
            return self.complete(thread_id, how)
        now = time.time()
        every = intention["every_s"]
        due = now + every if intention["trigger"] == "time" and every else None
        with self.store.db:
            self.store.db.execute(
                "UPDATE stream_threads SET status='pending', last_done=?, done_count=coalesce(done_count,0)+1, "
                "attempts=0, last_attempt=?, due_ts=? WHERE id=?", (now, now, due, int(thread_id)))
        self.note("thought", intention["title"], f"又做了一次：{intention['text']}"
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
            f"SELECT {self.THREAD_COLS} FROM stream_threads WHERE id=? AND status IN ('pending','waiting','active','stalled')",
            (int(thread_id),)).fetchone()
        if not row:
            return None
        intention = self._thread(row)
        due = time.time() + max(0.0, float(seconds))
        # "Not now" is a verdict, like done or cancel: the count of calls left unanswered starts over.
        # (Counting looked-and-postponed calls would stall an "偶尔" intention after a few busy evenings.)
        with self.store.db:
            self.store.db.execute(
                "UPDATE stream_threads SET status='waiting', due_ts=?, trigger='time', attempts=0, last_attempt=? "
                "WHERE id=?", (due, time.time(), int(thread_id)))
        self.note("thought", intention["title"], f"打算晚点再做：{intention['text']}"
                  + (f"（{why[:60]}）" if why else ""))
        return due

    def cancel(self, thread_id: int, why: str = "") -> bool:
        row = self.store.db.execute(
            f"SELECT {self.THREAD_COLS} FROM stream_threads WHERE id=? AND status IN ('pending','waiting','active','stalled')",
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

    def claim(self, thread_id: int, retry_after: float = RETRY_AFTER) -> dict | None:
        """Mark one attempt in progress. If that turn ends without a verdict it becomes due again after
        `retry_after`; after MAX_TRIES wake-ups in a row with no verdict (postpone resets the count) it
        stops waking (stalled) and waits on the list for one."""
        row = self.store.db.execute(
            f"SELECT {self.THREAD_COLS} FROM stream_threads WHERE id=? AND status IN ('pending','waiting','active')",
            (int(thread_id),)).fetchone()
        if not row:
            return None
        intention = self._thread(row)
        now = time.time()
        if (intention["attempts"] or 0) >= MAX_TRIES:
            with self.store.db:
                self.store.db.execute("UPDATE stream_threads SET status='stalled', due_ts=NULL WHERE id=?",
                                      (int(thread_id),))
            self.note("thought", intention["title"], f"叫了自己好几次都没做：{intention['text']}")
            return None
        with self.store.db:
            self.store.db.execute(
                "UPDATE stream_threads SET status='active', due_ts=?, attempts=coalesce(attempts,0)+1, last_attempt=? "
                "WHERE id=?", (now + max(30.0, float(retry_after)), now, int(thread_id)))
        intention["attempts"] = (intention["attempts"] or 0) + 1
        return intention

    def sweep(self, now: float | None = None) -> int:
        """Past their deadline and still open: they didn't happen. Say so once and let them go."""
        now = now or time.time()
        rows = self.store.db.execute(
            f"SELECT {self.THREAD_COLS} FROM stream_threads WHERE status IN ({','.join('?' * len(OPEN))}) "
            "AND until_ts IS NOT NULL AND until_ts <= ?", (*OPEN, now)).fetchall()
        for row in rows:
            intention = self._thread(row)
            with self.store.db:
                self.store.db.execute("UPDATE stream_threads SET status='expired', done_ts=? WHERE id=?",
                                      (now, intention["id"]))
            self.note("thought", intention["title"], f"这件没赶上，算了：{intention['text']}")
        return len(rows)

    def agenda(self, now: float | None = None, key: tuple | None = None) -> list[dict]:
        """Every intention not finished yet, whatever chat is open — the one list that is always in
        view. Due or stuck first, then the ones for `key` (the chat open now), then priority, newest."""
        now = now or time.time()
        self.sweep(now)
        rows = self.store.db.execute(
            f"SELECT {self.THREAD_COLS} FROM stream_threads WHERE status IN ({','.join('?' * len(OPEN))}) "
            "AND done_ts IS NULL", OPEN).fetchall()
        items = [self._thread(row) for row in rows]
        key = tuple(key) if key else None

        def order(i):
            pressing = i["status"] == "stalled" or (i["trigger"] == "time" and i["due_ts"] and i["due_ts"] <= now)
            here = key is not None and (i["target_channel"], i["target_chat"]) == key
            return (0 if pressing else 1, 0 if here else 1, -float(i["priority"] or 3), -i["ts"])
        return sorted(items, key=order)

    def actionable(self, now: float | None = None) -> list[dict]:
        """The ones waiting on me rather than on the clock: a free moment is when they come to mind.
        Repeating ones only once their interval since the last time has passed."""
        now = now or time.time()
        out = []
        for i in self.agenda(now):
            if i["status"] == "stalled":
                out.append(i)
            elif i["trigger"] == "time":
                continue            # the clock wakes those in their own chat
            elif i["kind"] == "repeat" and i["every_s"] and i["last_done"] and now - i["last_done"] < i["every_s"]:
                continue            # done recently enough
            else:
                out.append(i)
        return out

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

    def threads(self, days: float | None = None) -> list[dict]:
        """Open intentions for the console and the old paths (all of them unless `days` is given)."""
        rows = self.store.db.execute(
            f"SELECT {self.THREAD_COLS} FROM stream_threads WHERE status IN ({','.join('?' * len(OPEN))}) "
            "AND done_ts IS NULL AND ts > ? ORDER BY ts", (*OPEN, time.time() - days * 86400 if days else 0)).fetchall()
        out = []
        for row in rows:
            intention = self._thread(row)
            intention["since"] = time.strftime("%m-%d %H:%M", time.localtime(intention["ts"]))
            intention["chat"] = intention["title"]
            intention["todo"] = intention["text"]
            out.append(intention)
        return out

    def history(self, days: float = 3, limit: int = 20) -> list[dict]:
        """Intentions that ended lately — done, cancelled or expired — newest first, for the console."""
        rows = self.store.db.execute(
            f"SELECT {self.THREAD_COLS} FROM stream_threads WHERE status IN ('done','cancelled','expired') "
            "AND done_ts > ? ORDER BY done_ts DESC LIMIT ?", (time.time() - days * 86400, limit)).fetchall()
        return [self._thread(row) for row in rows]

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
