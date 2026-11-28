"""Long-term memory of the one person: what to keep, what comes back by itself, what to dig for.

* memory stream (Generative Agents): every closed session becomes an episode with an
  importance score and the people involved; facts and diary entries live alongside.
  Nothing is deleted — memories fade from *recall*, not from storage.
* involuntary recall: opening a chat uses the screen and the people as cues; score =
  relevance × recency × importance; recalling a memory makes it fade slower (aurabot's
  forgetting curve).  Shown as "想起来的事".
* active recall: the ``recall`` tool searches memories, facts, person profiles, findings.
* person profiles (MaiBot person_profile / aurabot 人物小档案): a short profile per person,
  refreshed in the background from what they said, throttled.
* mood (aurabot): one slow variable pushed by being praised / teased / scolded, decaying
  with a half-life; colours the replies a little.
* reflection (Generative Agents / dsh-fish-soul's nightly diary): after a quiet stretch the
  day's episodes become a diary entry, an important memory of its own.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from collections import Counter

log = logging.getLogger(__name__)

PROFILE_PROMPT = """你在给自己记一个人的小档案（只给自己看）。根据旧档案和新的聊天，写一段不超过 150 字的人物档案：
这个人是谁（称呼、身份、和我的关系）、ta 在意/喜欢什么、最近在忙什么、说话习惯、和我之间的梗或约定。
只写聊天里有依据的事，区分 ta 的玩笑和真事；旧档案里过时的信息改掉。只输出档案正文。"""

SELF_PROMPT = """根据你最近几篇日记，用第一人称写 2-3 句“我最近的状况”：最近在忙什么、心情和状态怎么样、在惦记什么事。
只写日记里有的，口语，别写成简介。只输出正文。"""

REFLECT_PROMPT = """你是这个人自己，现在空下来了，回顾一下刚才这段时间（材料是你自己的记录）。
用第一人称、口语、像随手记的日记写 3-6 句：发生了什么、和谁聊了什么、自己的感受、还有什么没办完或者想接着做的。
不要编材料里没有的事。只输出日记正文。"""

WARM = re.compile(r"可爱|喜欢你|好棒|厉害|谢谢|爱你|好耶|哈哈|笑死|贴贴|么么|抱抱|真好|太强")
COLD = re.compile(r"滚|烦死|傻[逼b]|闭嘴|无语|没情商|讨厌你|有病|恶心|别烦")


def _grams(text: str) -> Counter:
    s = "".join(text.split()).casefold()
    return Counter(s[i:i + 2] for i in range(len(s) - 1))


def _relevance(cue: Counter, text: str) -> float:
    other = _grams(text)
    if not cue or not other:
        return 0.0
    overlap = sum((cue & other).values())
    return overlap / math.sqrt(sum(cue.values()) * sum(other.values()))


class Memory:
    def __init__(self, store, llm):
        self.store = store
        self.llm = llm
        with store.db:
            store.db.executescript("""
                CREATE TABLE IF NOT EXISTS focus_memory (
                    id INTEGER PRIMARY KEY, ts REAL, kind TEXT, chat TEXT, people TEXT, text TEXT,
                    importance REAL, recalls INTEGER DEFAULT 0, last_recalled REAL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS focus_people (
                    person TEXT PRIMARY KEY, name TEXT, profile TEXT, updated REAL, through REAL);
                CREATE TABLE IF NOT EXISTS focus_mood (id INTEGER PRIMARY KEY, value REAL, ts REAL);
                CREATE TABLE IF NOT EXISTS focus_warmth (person TEXT PRIMARY KEY, value REAL, ts REAL);
            """)
        self._migrate()
        self._tasks: set[asyncio.Task] = set()
        self.last_reflection = time.time()
        self.touched: set[int] = set()

    def _migrate(self):
        """Columns added after the first version; a migration log so seeding is idempotent."""
        cols = {r[1] for r in self.store.db.execute("PRAGMA table_info(focus_memory)")}
        with self.store.db:
            for name, decl in (("chat_key", "TEXT DEFAULT ''"), ("private", "INTEGER DEFAULT 0"),
                               ("person_ids", "TEXT DEFAULT '[]'"), ("source", "TEXT")):
                if name not in cols:
                    self.store.db.execute(f"ALTER TABLE focus_memory ADD COLUMN {name} {decl}")
            self.store.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS focus_memory_source ON focus_memory(source) "
                                  "WHERE source IS NOT NULL")
            self.store.db.execute("CREATE TABLE IF NOT EXISTS focus_migrations (id TEXT PRIMARY KEY, done REAL)")

    def begin_session(self):
        """Each look at a chat may strengthen a memory once (no double reinforcement)."""
        self.touched = set()

    SEED = "focus_memory_seed_v1"

    def seed(self, cfg):
        """Bring in what Twin already knew (relationship impressions, the stream). Idempotent: every
        row carries its source id, and the migration is marked done only after it all went in."""
        if self.store.db.execute("SELECT 1 FROM focus_migrations WHERE id=?", (self.SEED,)).fetchone():
            return 0
        added = 0
        with self.store.db:
            # Rows from the first, non-idempotent seeding (no source id) are redone properly.
            self.store.db.execute("DELETE FROM focus_memory WHERE source IS NULL AND kind='episode' AND importance=3.0 "
                                  "AND (text LIKE '说了：%' OR text LIKE '想：%' OR text LIKE '在做：%')")
            try:
                rows = self.store.db.execute("SELECT channel, chat, text FROM impressions").fetchall()
            except Exception:
                rows = []
            for channel, chat, text in rows:
                if not text or chat.endswith("@chatroom"):
                    continue
                last = self.store.db.execute("SELECT json_extract(payload,'$.chat_title') FROM messages WHERE channel=? "
                                             "AND chat=? ORDER BY ts DESC LIMIT 1", (channel, chat)).fetchone()
                name = last[0] if last and last[0] else chat
                cur = self.store.db.execute("INSERT OR IGNORE INTO focus_people VALUES (?,?,?,?,?)",
                                            (chat, name, " ".join(text.split())[:300], time.time() - 7200, 0))
                added += cur.rowcount
            try:
                stream = self.store.db.execute(
                    "SELECT id, ts, kind, channel, chat, title, text FROM stream WHERE ts > ? "
                    "AND kind IN ('said','thought','did') ORDER BY id", (time.time() - 3 * 86400,)).fetchall()
            except Exception:
                stream = []
            for sid, ts, kind, channel, chat, title, text in stream[-400:]:
                label = {"said": "说了：", "thought": "想：", "did": "在做："}[kind]
                key = f"{channel}|{chat}" if chat else ""
                private = bool(chat) and not str(chat).endswith("@chatroom")
                cur = self.store.db.execute(
                    "INSERT OR IGNORE INTO focus_memory (ts, kind, chat, people, text, importance, chat_key, private, "
                    "person_ids, source) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (ts, "episode", title or "", "[]", f"{label}{text[:300]}", 3.0, key, int(private),
                     json.dumps([chat] if private else []), f"stream:{sid}"))
                added += cur.rowcount
            self.store.db.execute("INSERT INTO focus_migrations VALUES (?, ?)", (self.SEED, time.time()))
        return added

    # -- writing ----------------------------------------------------------------------------
    def remember(self, kind: str, text: str, *, chat: str = "", people: list[str] | None = None,
                 importance: float = 3.0, ts: float | None = None, chat_key: str = "", private: bool = False,
                 person_ids: list[str] | None = None) -> int:
        """people = display names; person_ids = stable platform ids (the identity that matters)."""
        dup = self.store.db.execute("SELECT id FROM focus_memory WHERE kind=? AND text=? AND ts>?",
                                    (kind, text, time.time() - 86400)).fetchone()
        if dup:
            return dup[0]
        with self.store.db:
            cur = self.store.db.execute(
                "INSERT INTO focus_memory (ts, kind, chat, people, text, importance, chat_key, private, person_ids) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (ts or time.time(), kind, chat, json.dumps(people or [], ensure_ascii=False), text, importance,
                 chat_key, int(private), json.dumps(person_ids or [])))
        return cur.lastrowid

    @staticmethod
    def importance(text: str, actions: list[str]) -> float:
        """1–10, the way a person would weigh it: did I do something, promise, feel, get alarmed."""
        score = 2.0
        if any(a.startswith("说了") for a in actions):
            score += 1.5
        if any(not a.startswith("说了") for a in actions):
            score += 1.0
        if re.search(r"答应|记得|回头|明天|下次|约|一定|提醒", text):
            score += 2.0
        if re.search(r"tell_owner|生病|难过|吵架|喜欢|表白|借钱|出事|哭", text):
            score += 2.5
        if WARM.search(text) or COLD.search(text):
            score += 1.0
        return min(10.0, score)

    # -- recall -------------------------------------------------------------------------------
    COLS = "id, ts, kind, chat, person_ids, text, importance, recalls, last_recalled, chat_key, private"

    def score(self, row, cue: Counter, people: set[str], now: float) -> float:
        _id, ts, kind, chat, people_json, text, importance, recalls, last_recalled = row[:9]
        hours = max(0.0, (now - max(ts, last_recalled or 0)) / 3600)
        # Recalled memories fade slower: the half-life grows with each recall.
        half_life = 24.0 * (1 + recalls) * (2 if importance >= 7 else 1)
        recency = 0.5 ** (hours / half_life)
        relevance = _relevance(cue, text)
        try:
            who = set(json.loads(people_json or "[]"))
        except ValueError:
            who = set()
        person_bonus = 0.15 if people & who else 0.0
        return relevance * 1.0 + person_bonus + 0.25 * recency + 0.03 * importance

    @staticmethod
    def visible(row, scope_key: str, scope_people: set[str]) -> bool:
        """What may come to mind *here* (session isolation): this chat's own past, facts and things
        I said about myself anywhere; in a private chat also what involved this same person.
        Other private chats and diaries never surface by themselves in another chat."""
        kind, chat_key, private = row[2], row[9] or "", bool(row[10])
        if kind in ("fact", "self", "self_now"):
            return True
        if chat_key and chat_key == scope_key:
            return True
        if not scope_key:                      # nothing open: thinking alone, everything is mine
            return True
        try:
            ids = set(json.loads(row[4] or "[]"))
        except ValueError:
            ids = set()
        scope_is_private = not scope_key.endswith("@chatroom")
        return scope_is_private and not private and bool(ids & scope_people)

    def involuntary(self, cue_text: str, person_ids: list[str], exclude_after: float, scope_key: str = "",
                    limit: int = 3) -> list[str]:
        """What comes to mind by itself when looking at this screen (only older things, not what's already shown)."""
        cue = _grams(cue_text[-1500:])
        if not cue:
            return []
        now = time.time()
        people = set(person_ids)
        rows = [r for r in self.store.db.execute(
            f"SELECT {self.COLS} FROM focus_memory WHERE ts < ? ORDER BY ts DESC LIMIT 600", (exclude_after,))
            if self.visible(r, scope_key, people)]
        scored = sorted(((self.score(r, cue, people, now), r) for r in rows), key=lambda x: x[0], reverse=True)
        out = []
        for value, row in scored[:limit]:
            if value < 0.42 or _relevance(cue, row[5]) < 0.08:
                break
            self._touch(row[0])
            out.append(self._line(row))
        # Attention drift (MaiBot): now and then a loosely related old thing crosses the mind.
        import random
        if random.random() < 0.15:
            loose = [r for v, r in scored[limit:limit + 30] if 0.25 <= v < 0.42 and r[2] in ("episode", "fact", "self")]
            if loose:
                row = random.choice(loose)
                out.append("随便想到的：" + self._line(row))
        return out

    def search(self, query: str, person_ids: list[str] | None = None, limit: int = 6, scope_key: str = "") -> list[str]:
        """Deliberate recall: everything is searchable, but what came from another private chat is
        marked so it isn't repeated here."""
        cue = _grams(query)
        now = time.time()
        people = set(person_ids or [])
        rows = self.store.db.execute(f"SELECT {self.COLS} FROM focus_memory ORDER BY ts DESC LIMIT 3000").fetchall()
        scored = sorted(((self.score(r, cue, people, now), r) for r in rows), key=lambda x: x[0], reverse=True)
        out = []
        for value, row in scored[:limit * 2]:
            try:
                ids = set(json.loads(row[4] or "[]"))
            except ValueError:
                ids = set()
            if _relevance(cue, row[5]) < 0.05 and not (people & ids):
                continue
            self._touch(row[0])
            line = self._line(row)
            if scope_key and not self.visible(row, scope_key, people):
                line += "（这是别处的私事，别在这里说出来）"
            out.append(line)
            if len(out) >= limit:
                break
        return out

    def _touch(self, memory_id: int):
        """Recalling strengthens a memory — once per session, and at most once an hour."""
        if memory_id in self.touched:
            return
        self.touched.add(memory_id)
        with self.store.db:
            self.store.db.execute("UPDATE focus_memory SET recalls = min(recalls + 1, 12), last_recalled = ? "
                                  "WHERE id = ? AND last_recalled < ?", (time.time(), memory_id, time.time() - 3600))

    @staticmethod
    def _line(row) -> str:
        _id, ts, kind, chat, _people, text = row[:6]
        private = bool(row[10]) if len(row) > 10 else False
        label = {"episode": "", "fact": "知道的：", "diary": "日记：", "self": ""}.get(kind, "")
        where = f"在「{chat}」{'（私聊）' if private else ''}" if chat and kind == "episode" else ""
        return f"{time.strftime('%m-%d %H:%M', time.localtime(ts))} {where}{label}{text}"

    # -- people ---------------------------------------------------------------------------------
    def profile(self, person: str) -> str:
        row = self.store.db.execute("SELECT name, profile FROM focus_people WHERE person=?", (person,)).fetchone()
        return f"{row[0]}：{row[1]}" if row and row[1] else ""

    def refresh_profiles(self, key, people: list[tuple[str, str]]):
        """Background: update up to three people's profiles from what they said since last time."""
        for person, name in people[:3]:
            row = self.store.db.execute("SELECT profile, updated, through FROM focus_people WHERE person=?",
                                        (person,)).fetchone()
            old, updated, through = (row or ("", 0.0, 0.0))
            if time.time() - (updated or 0) < 1800:
                continue
            lines = [m for m in self.store.recent(key, 120)
                     if m.ts > (through or 0) and (m.sender_id == person or m.outgoing)]
            theirs = [m for m in lines if m.sender_id == person]
            if len(theirs) < 4:
                continue
            material = "\n".join(f"{'我' if m.outgoing else name}: {m.render(160)}" for m in lines[-60:])
            self._spawn(self._update_profile(person, name, old or "", material, lines[-1].ts))

    async def _update_profile(self, person: str, name: str, old: str, material: str, through: float):
        try:
            text = await asyncio.wait_for(self.llm.complete(
                PROFILE_PROMPT, f"这个人：{name}\n旧档案：{old or '（没有）'}\n新的聊天：\n{material}"), 60)
        except Exception as error:
            log.info("profile update failed for %s: %s", name, error)
            return
        text = " ".join(text.split())[:300]
        if text:
            with self.store.db:
                self.store.db.execute("INSERT OR REPLACE INTO focus_people VALUES (?,?,?,?,?)",
                                      (person, name, text, time.time(), through))

    # -- mood -------------------------------------------------------------------------------------
    def mood(self) -> float:
        row = self.store.db.execute("SELECT value, ts FROM focus_mood WHERE id=1").fetchone()
        if not row:
            return 0.0
        value, ts = row
        return value * 0.5 ** ((time.time() - ts) / (2 * 3600))   # half-life two hours

    def feel(self, texts: list[str]):
        delta = sum(0.15 for t in texts if WARM.search(t)) - sum(0.3 for t in texts if COLD.search(t))
        if not delta:
            return
        value = max(-1.0, min(1.0, self.mood() + delta))
        with self.store.db:
            self.store.db.execute("INSERT OR REPLACE INTO focus_mood VALUES (1, ?, ?)", (value, time.time()))

    def mood_words(self) -> str:
        v = self.mood()
        if v > 0.5:
            return "心情很好，有点兴奋"
        if v > 0.15:
            return "心情不错"
        if v < -0.5:
            return "有点不开心，不太想多说"
        if v < -0.15:
            return "有点烦"
        return "平常"

    # -- how each person has been treating me ---------------------------------------------------------
    def warmth(self, person: str) -> float:
        row = self.store.db.execute("SELECT value, ts FROM focus_warmth WHERE person=?", (person,)).fetchone()
        if not row:
            return 0.0
        return row[0] * 0.5 ** ((time.time() - row[1]) / (3 * 86400))   # fades over days

    def warmth_update(self, person: str, text: str):
        delta = (0.12 if WARM.search(text) else 0.0) - (0.25 if COLD.search(text) else 0.0)
        if not delta:
            return
        value = max(-1.0, min(1.0, self.warmth(person) + delta))
        with self.store.db:
            self.store.db.execute("INSERT OR REPLACE INTO focus_warmth VALUES (?,?,?)", (person, value, time.time()))

    def warmth_words(self, person: str) -> str:
        v = self.warmth(person)
        if v > 0.4:
            return "挺热情的"
        if v > 0.15:
            return "还挺友好"
        if v < -0.4:
            return "有点不高兴/冷淡"
        if v < -0.15:
            return "有点冷淡"
        return ""

    # -- reflection ---------------------------------------------------------------------------------
    def maybe_reflect(self, episodes: list, idle_seconds: float):
        recent = [e for e in episodes if e.ts > self.last_reflection]
        if idle_seconds < 20 * 60 or len(recent) < 6:
            return
        self.last_reflection = time.time()
        material = "\n".join(f"{time.strftime('%H:%M', time.localtime(e.ts))} 在「{e.chat}」：{e.text}" for e in recent)
        self._spawn(self._reflect(material))

    async def _reflect(self, material: str):
        try:
            text = await asyncio.wait_for(self.llm.complete(REFLECT_PROMPT, material), 90)
        except Exception as error:
            log.info("reflection failed: %s", error)
            return
        text = text.strip()
        if text:
            self.remember("diary", text[:800], importance=7.0)
            await self._update_self()

    async def _update_self(self):
        """The slow layer of who I am right now, rebuilt from the latest diary entries."""
        diaries = [t for (t,) in self.store.db.execute(
            "SELECT text FROM focus_memory WHERE kind='diary' ORDER BY ts DESC LIMIT 4")]
        if not diaries:
            return
        try:
            text = await asyncio.wait_for(self.llm.complete(SELF_PROMPT, "\n\n".join(reversed(diaries))), 60)
        except Exception as error:
            log.info("self update failed: %s", error)
            return
        if text.strip():
            with self.store.db:
                self.store.db.execute("DELETE FROM focus_memory WHERE kind='self_now'")
            self.remember("self_now", " ".join(text.split())[:400], importance=6.0)

    def self_now(self) -> str:
        row = self.store.db.execute("SELECT text FROM focus_memory WHERE kind='self_now' ORDER BY ts DESC LIMIT 1").fetchone()
        return row[0] if row else ""

    def familiarity(self, key) -> str:
        """How well I know this chat: how much we've talked, and when last."""
        row = self.store.db.execute(
            "SELECT count(*), sum(json_extract(payload,'$.outgoing')), max(ts), min(ts) FROM messages "
            "WHERE channel=? AND chat=?", key).fetchone()
        total, mine, last, first = row[0] or 0, row[1] or 0, row[2], row[3]
        if not total:
            return "第一次聊"
        days = (time.time() - first) / 86400 if first else 0
        level = "很熟" if mine >= 200 else "挺熟" if mine >= 50 else "聊过一些" if mine >= 8 else "不太熟"
        return f"{level}（{int(days)} 天里聊过 {total} 条，我说了 {mine} 条）"

    def _spawn(self, coro):
        try:
            task = asyncio.get_running_loop().create_task(coro)
        except RuntimeError:
            coro.close()
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
