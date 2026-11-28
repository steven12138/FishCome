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
from pathlib import Path

log = logging.getLogger(__name__)

PROFILE_PROMPT = """你在给自己记一个人的小档案（只给自己看）。根据旧档案和新的聊天，写一段不超过 150 字的人物档案：
这个人是谁（称呼、身份、和我的关系）、ta 在意/喜欢什么、最近在忙什么、说话习惯、和我之间的梗或约定。
只写聊天里有依据的事，区分 ta 的玩笑和真事；旧档案里过时的信息改掉。只输出档案正文。"""

SELF_PROMPT = """你是这个人自己。根据最近几篇日记、最近自己看过的东西和当前的兴趣/自我认识，慢慢更新“现在的我”。
只输出 JSON：
{"self_now": "第一人称 2-3 句我最近的状况：在忙什么、状态怎么样、惦记什么（只写日记里有的，口语）",
 "interests": ["现在真正感兴趣、会想主动去看的东西，3-8 个短词组"],
 "traits": ["最近对自己的新发现（0-2 条，第一人称一句话，只写日记里反复出现、确实成立的）"]}
interests：一直感兴趣的继续留着；最近反复聊到/主动去看的可以加进来；很久没碰、明显没兴趣了的就去掉。别一次换掉一大半，人的兴趣是慢慢变的。
traits 不是人设简介，是“我发现自己…”这种慢慢积累的认识；没有就给空数组。不要编日记里没有的东西。"""

REFLECT_PROMPT = """你是这个人自己，现在空下来了，回顾一下刚才这段时间（材料是你自己的记录）。
用第一人称、口语、像随手记的日记写 3-6 句：发生了什么、和谁聊了什么、自己的感受、还有什么没办完或者想接着做的。
不要编材料里没有的事。只输出日记正文。"""

WARM = re.compile(r"可爱|喜欢你|好棒|厉害|谢谢|爱你|好耶|哈哈|笑死|贴贴|么么|抱抱|真好|太强")
COLD = re.compile(r"滚|傻[逼b]|闭嘴|讨厌你|有病|恶心|别烦")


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
    def __init__(self, store, llm, bonds: dict[str, float] | None = None):
        self.store = store
        self.llm = llm
        # Standing relationship per person (owner = 1.0): warmth drifts back to it, never below it
        # for the closest bonds. A rough word from the owner does not make it a stranger.
        self.bonds: dict[str, float] = dict(bonds or {})
        with store.db:
            store.db.executescript("""
                CREATE TABLE IF NOT EXISTS focus_memory (
                    id INTEGER PRIMARY KEY, ts REAL, kind TEXT, chat TEXT, people TEXT, text TEXT,
                    importance REAL, recalls INTEGER DEFAULT 0, last_recalled REAL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS focus_people (
                    person TEXT PRIMARY KEY, name TEXT, profile TEXT, updated REAL, through REAL);
                CREATE TABLE IF NOT EXISTS focus_mood (id INTEGER PRIMARY KEY, value REAL, ts REAL);
                CREATE TABLE IF NOT EXISTS focus_warmth (person TEXT PRIMARY KEY, value REAL, ts REAL);
                CREATE TABLE IF NOT EXISTS focus_knowledge (
                    topic TEXT PRIMARY KEY, domain TEXT DEFAULT '', familiarity TEXT DEFAULT 'unknown',
                    understanding TEXT DEFAULT '', source TEXT DEFAULT '', confidence REAL DEFAULT 0.3,
                    interest REAL DEFAULT 0.3, encounters INTEGER DEFAULT 0,
                    last_encountered REAL, updated REAL);
                CREATE TABLE IF NOT EXISTS focus_memes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT UNIQUE NOT NULL,
                    concept TEXT DEFAULT '', mood TEXT DEFAULT '', self_portrait INTEGER DEFAULT 0,
                    created REAL, last_used REAL DEFAULT 0, uses INTEGER DEFAULT 0, source TEXT DEFAULT '');
                CREATE INDEX IF NOT EXISTS focus_memes_used ON focus_memes(last_used);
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
        self._seed_memes()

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

    # -- personal knowledge: sparse, dyadic, learned through encounters ---------------------------
    KNOW_FAMILIARITY = {"expert", "familiar", "partial", "heard_of", "unknown", "misunderstood"}

    @staticmethod
    def _unit(value, default: float) -> float:
        try:
            return max(0.0, min(1.0, float(value)))
        except (TypeError, ValueError):
            return default

    def note_knowledge(self, topic: str, familiarity: str = "partial", understanding: str = "",
                       source: str = "", interest=None, confidence=None, domain: str = "") -> str:
        """The agent's own knowledge, not the base model's. A topic's level only moves through
        encounters: heard_of → partial → familiar → expert, and can stay unknown."""
        topic = " ".join(str(topic or "").split())[:80]
        if not topic:
            return ""
        familiarity = familiarity if familiarity in self.KNOW_FAMILIARITY else "partial"
        understanding = " ".join(str(understanding or "").split())[:400]
        source = " ".join(str(source or "").split())[:120]
        domain = " ".join(str(domain or "").split())[:80]
        now = time.time()
        row = self.store.db.execute(
            "SELECT domain, familiarity, understanding, source, interest, confidence FROM focus_knowledge WHERE topic=?",
            (topic,)).fetchone()
        if not row and familiarity in {"familiar", "expert"} and not any(
                marker in source for marker in ("本来", "专业", "教育", "长期", "persona", "学过")):
            familiarity = "partial"     # one encounter cannot create expertise out of nothing
        if row:
            old = dict(zip(("domain", "familiarity", "understanding", "source", "interest", "confidence"), row))
            with self.store.db:
                self.store.db.execute(
                    "UPDATE focus_knowledge SET domain=?, familiarity=?, understanding=?, source=?, "
                    "interest=?, confidence=?, encounters=encounters+1, last_encountered=?, updated=? WHERE topic=?",
                    (domain or old["domain"], familiarity, understanding or old["understanding"],
                     source or old["source"], self._unit(interest, old["interest"]),
                     self._unit(confidence, old["confidence"]), now, now, topic))
        else:
            with self.store.db:
                self.store.db.execute(
                    "INSERT INTO focus_knowledge (topic, domain, familiarity, understanding, source, confidence, "
                    "interest, encounters, last_encountered, updated) VALUES (?,?,?,?,?,?,?,1,?,?)",
                    (topic, domain, familiarity, understanding, source,
                     self._unit(confidence, 0.3), self._unit(interest, 0.3), now, now))
        return topic

    def knowledge_for(self, text: str, limit: int = 4) -> list[dict]:
        """Sparse lexical retrieval over personal knowledge (not embeddings, not the model's memory)."""
        cue = _grams(text or "")
        if not cue:
            return []
        rows = self.store.db.execute(
            "SELECT topic, domain, familiarity, understanding, source, confidence, interest, encounters, "
            "last_encountered FROM focus_knowledge ORDER BY last_encountered DESC LIMIT 200").fetchall()
        scored = []
        for row in rows:
            topic, domain, familiarity, understanding, source, confidence, interest, encounters, seen = row
            score = sum((cue & _grams(" ".join((topic, domain, understanding)))).values())
            if score >= 2:
                scored.append((score, row))
        scored.sort(key=lambda item: (item[0], item[1][8] or 0), reverse=True)
        out = []
        for _, (topic, domain, familiarity, understanding, source, confidence, interest, encounters, seen) in scored[:limit]:
            out.append({"topic": topic, "domain": domain, "familiarity": familiarity,
                        "understanding": understanding, "source": source, "confidence": confidence,
                        "interest": interest, "encounters": encounters, "last_encountered": seen})
        return out

    # -- memes: pictures I drew, kept for a later mood -------------------------------
    MEME_SEED = "focus_memes_seed_v1"

    @staticmethod
    def _mood_tag(text: str) -> str:
        for word in ("开心", "无语", "累", "烦", "馋", "委屈", "生气", "害羞", "困", "得意", "震惊", "难过",
                     "尴尬", "兴奋", "摆烂"):
            if word in (text or ""):
                return word
        return ""

    def _seed_memes(self) -> int:
        """Bring pictures drawn before the library existed in from the tool traces."""
        if self.store.db.execute("SELECT 1 FROM focus_migrations WHERE id=?", (self.MEME_SEED,)).fetchone():
            return 0
        rows = self.store.db.execute(
            "SELECT payload FROM traces WHERE stage='tool' AND payload LIKE '%\"draw_meme\"%' ORDER BY ts").fetchall()
        media = (self.store.path.parent / "media").resolve()
        added = 0
        for (payload,) in rows:
            try:
                data = json.loads(payload)
            except (TypeError, ValueError):
                continue
            if not isinstance(data, dict) or data.get("tool") != "draw_meme":
                continue
            result = data.get("result") if isinstance(data.get("result"), dict) else {}
            path = str(result.get("path") or "")
            if not path:
                continue
            try:
                image = Path(path).resolve(strict=True)
                image.relative_to(media)
            except (OSError, RuntimeError, ValueError):
                continue
            args = data.get("args") if isinstance(data.get("args"), dict) else {}
            concept = str(args.get("concept") or "")[:600]
            with self.store.db:
                cur = self.store.db.execute(
                    "INSERT OR IGNORE INTO focus_memes (path, concept, mood, self_portrait, created, source) "
                    "VALUES (?,?,?,?,?,?)",
                    (str(image), concept, str(args.get("mood") or self._mood_tag(concept)),
                     int(bool(args.get("self_portrait"))), image.stat().st_mtime, "trace"))
                added += max(0, cur.rowcount)
        with self.store.db:
            self.store.db.execute("INSERT OR REPLACE INTO focus_migrations (id, done) VALUES (?, ?)",
                                  (self.MEME_SEED, time.time()))
        if added:
            log.info("focus: recovered %d memes from traces", added)
        return added

    def remember_meme(self, path, concept: str = "", mood: str = "", self_portrait: bool = False) -> int:
        """Keep a drawn picture so a later mood can reuse it instead of drawing again."""
        image = Path(path).resolve()
        media = (self.store.path.parent / "media").resolve()
        image.relative_to(media)
        mood = (mood or self._mood_tag(concept)).strip()[:40]
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO focus_memes (path, concept, mood, self_portrait, created, source) "
                "VALUES (?,?,?,?,?,'draw') ON CONFLICT(path) DO UPDATE SET "
                "concept=excluded.concept, mood=excluded.mood, self_portrait=excluded.self_portrait",
                (str(image), (concept or "")[:600], mood, int(bool(self_portrait)), time.time()))
            row = self.store.db.execute("SELECT id FROM focus_memes WHERE path=?", (str(image),)).fetchone()
        return row[0] if row else 0

    def _meme_rows(self) -> list[dict]:
        rows = self.store.db.execute(
            "SELECT id, path, concept, mood, self_portrait, created, last_used, uses "
            "FROM focus_memes ORDER BY last_used ASC, created DESC LIMIT 200").fetchall()
        out = []
        for meme_id, path, concept, mood, portrait, created, used, uses in rows:
            image = Path(path)
            if not image.is_file():
                continue
            out.append({"id": meme_id, "path": path, "concept": concept or "", "mood": mood or "",
                        "self_portrait": bool(portrait), "created": created or 0,
                        "last_used": used or 0, "uses": uses or 0})
        return out

    def memes(self, limit: int = 10, query: str = "") -> list[dict]:
        """Least-recently-used first; with a cue, best lexical match first."""
        found = self._meme_rows()
        cue = _grams(query or "")
        needle = (query or "").strip()
        if cue or needle:
            for meme in found:
                text = " ".join((meme["concept"], meme["mood"]))
                meme["score"] = sum((cue & _grams(text)).values())
                if needle and needle in text:
                    meme["score"] += 3
                if meme["mood"] and meme["mood"] in needle:
                    meme["score"] += 3
            found = [m for m in found if m.get("score", 0) > 0]
            found.sort(key=lambda m: (m["score"], -m["last_used"]), reverse=True)
        return found[:max(1, limit)]

    def meme(self, meme_id: int) -> dict | None:
        return next((m for m in self._meme_rows() if m["id"] == meme_id), None)

    def use_meme(self, meme_id: int):
        with self.store.db:
            self.store.db.execute("UPDATE focus_memes SET uses=uses+1, last_used=? WHERE id=?",
                                  (time.time(), meme_id))

    def meme_candidates(self, query: str = "", limit: int = 8, rest: float = 6 * 3600) -> list[dict]:
        """Auto-pick fresh stickers first; after enough rest, even a well-used one comes back."""
        found = self.memes(limit=50, query=query)
        cutoff = time.time() - rest
        fresh = [m for m in found if m["last_used"] < cutoff]
        return (fresh or found)[:max(1, limit)]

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
            f"SELECT {self.COLS} FROM focus_memory WHERE ts < ? AND kind NOT IN ('interest','trait','self_now') "
            "ORDER BY ts DESC LIMIT 600", (exclude_after,))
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
        rows = self.store.db.execute(f"SELECT {self.COLS} FROM focus_memory WHERE kind NOT IN ('interest','trait','self_now') "
                                     "ORDER BY ts DESC LIMIT 3000").fetchall()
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
        return value * 0.5 ** ((time.time() - ts) / (4 * 3600))   # half-life four hours

    def feel(self, texts: list[str]):
        warm = sum(1 for t in texts if WARM.search(t))
        cold = sum(1 for t in texts if COLD.search(t))
        delta = min(0.3, 0.12 * warm) - min(0.15, 0.08 * cold)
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
            return "有点累，但正常聊天"
        if v < -0.15:
            return "有点平淡，但正常聊天"
        return "平常"

    def mood_tags(self) -> str:
        """Search words for the meme library, not a thing to say out loud."""
        v = self.mood()
        if v > 0.5:
            return "开心 兴奋 得意"
        if v > 0.15:
            return "开心 轻松"
        if v < -0.5:
            return "累 烦 难过 摆烂"
        if v < -0.15:
            return "累 平淡"
        return ""

    # -- how each person has been treating me ---------------------------------------------------------
    def warmth(self, person: str) -> float:
        base = self.bonds.get(person, 0.0)
        row = self.store.db.execute("SELECT value, ts FROM focus_warmth WHERE person=?", (person,)).fetchone()
        if not row:
            return base
        value = base + (row[0] - base) * 0.5 ** ((time.time() - row[1]) / (3 * 86400))   # fades over days
        return max(value, base) if base >= 0.9 else value

    def warmth_update(self, person: str, text: str):
        delta = (0.12 if WARM.search(text) else 0.0) - (0.25 if COLD.search(text) else 0.0)
        if not delta:
            return
        value = max(-1.0, min(1.0, self.warmth(person) + delta))
        with self.store.db:
            self.store.db.execute("INSERT OR REPLACE INTO focus_warmth VALUES (?,?,?)", (person, value, time.time()))

    def warmth_words(self, person: str) -> str:
        v = self.warmth(person)
        if v >= 0.9:
            return "最亲近、最喜欢的人（好感满格）"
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
        """The slow layer of who I am right now — state, interests, self-knowledge — rebuilt from
        the latest diary entries. The configured persona stays the core; this drifts on top of it."""
        diaries = [t for (t,) in self.store.db.execute(
            "SELECT text FROM focus_memory WHERE kind='diary' ORDER BY ts DESC LIMIT 4")]
        if not diaries:
            return
        material = {
            "diaries": list(reversed(diaries)),
            "current_interests": self.interests(),
            "traits_so_far": self.traits(),
            "read_lately": [t for (t,) in self.store.db.execute(
                "SELECT topic FROM findings ORDER BY ts DESC LIMIT 8")],
        }
        try:
            raw = await asyncio.wait_for(self.llm.complete(SELF_PROMPT, json.dumps(material, ensure_ascii=False)), 60)
            data = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
        except Exception as error:
            log.info("self update failed: %s", error)
            return
        text = " ".join(str(data.get("self_now") or "").split())[:400]
        if text:
            with self.store.db:
                self.store.db.execute("DELETE FROM focus_memory WHERE kind='self_now'")
            self.remember("self_now", text, importance=6.0)
        interests = [" ".join(str(x).split())[:30] for x in data.get("interests") or [] if str(x).strip()][:8]
        if interests:
            old = self.interests()
            # People change slowly: keep at least half of what interested me before.
            kept = [x for x in old if x in interests]
            if old and len(kept) < len(old) // 2:
                interests = list(dict.fromkeys(interests + old[:len(old) // 2 - len(kept)]))[:8]
            with self.store.db:
                self.store.db.execute("DELETE FROM focus_memory WHERE kind='interest'")
            for topic in interests:
                self.remember("interest", topic, importance=5.0)
        for trait in [" ".join(str(x).split())[:120] for x in data.get("traits") or [] if str(x).strip()][:2]:
            if trait not in self.traits():
                self.remember("trait", trait, importance=6.0)
        with self.store.db:   # self-knowledge accumulates, but only the latest dozen stay in mind
            self.store.db.execute(
                "DELETE FROM focus_memory WHERE kind='trait' AND id NOT IN "
                "(SELECT id FROM focus_memory WHERE kind='trait' ORDER BY ts DESC LIMIT 12)")

    def interests(self) -> list[str]:
        """What I'm into lately (learned); empty until the first self-update."""
        return [t for (t,) in self.store.db.execute(
            "SELECT text FROM focus_memory WHERE kind='interest' ORDER BY id")]

    def traits(self) -> list[str]:
        return [t for (t,) in self.store.db.execute(
            "SELECT text FROM focus_memory WHERE kind='trait' ORDER BY ts DESC LIMIT 6")]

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
