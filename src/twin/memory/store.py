"""Local conversation history. Only delivered messages enter the transcript."""

import json
import sqlite3
import time
from dataclasses import asdict
from pathlib import Path

from ..events import Message

Chat = tuple[str, str]


class Store:
    def __init__(self, path: Path):
        self.path = path
        self.on_media_update = None   # callback(key, msg_id) when a late picture is attached
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA busy_timeout=3000")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS messages (
                channel TEXT, chat TEXT, id TEXT, ts REAL, payload TEXT,
                PRIMARY KEY(channel, chat, id)
            );
            CREATE INDEX IF NOT EXISTS timeline ON messages(channel, chat, ts);
            CREATE TABLE IF NOT EXISTS turns (
                channel TEXT, chat TEXT, ts REAL, focus TEXT, action TEXT,
                outcome TEXT, preview INTEGER,
                strength INTEGER DEFAULT 0, tone TEXT DEFAULT 'neutral', cue TEXT DEFAULT '',
                turn_id TEXT DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS turn_chat ON turns(channel, chat, ts);
            CREATE TABLE IF NOT EXISTS traces (
                turn_id TEXT, channel TEXT, chat TEXT, ts REAL, stage TEXT, payload TEXT
            );
            CREATE INDEX IF NOT EXISTS trace_turn ON traces(turn_id, ts);
            CREATE TABLE IF NOT EXISTS relevance (
                channel TEXT, chat TEXT, msg_id TEXT, ts REAL, score REAL,
                wake INTEGER, mode TEXT, reasons TEXT, features TEXT,
                PRIMARY KEY(channel, chat, msg_id)
            );
            CREATE INDEX IF NOT EXISTS relevance_chat ON relevance(channel, chat, ts);
            CREATE TABLE IF NOT EXISTS moments (channel TEXT, chat TEXT, preview INTEGER, ts REAL, tone TEXT,
                                                 PRIMARY KEY(channel, chat, preview));
            CREATE TABLE IF NOT EXISTS previews (channel TEXT, chat TEXT, payload TEXT);
            CREATE TABLE IF NOT EXISTS visits (topic TEXT, ts REAL);
            CREATE TABLE IF NOT EXISTS findings (topic TEXT PRIMARY KEY, ts REAL, payload TEXT);
            CREATE TABLE IF NOT EXISTS takeover (
                channel TEXT, chat TEXT, until REAL, PRIMARY KEY(channel, chat)
            );
            CREATE TABLE IF NOT EXISTS owner_pause (
                channel TEXT, chat TEXT, until REAL, PRIMARY KEY(channel, chat)
            );
            CREATE TABLE IF NOT EXISTS takeover_clock (
                channel TEXT, chat TEXT, seconds REAL NOT NULL, PRIMARY KEY(channel, chat)
            );
            CREATE TABLE IF NOT EXISTS send_mode (
                channel TEXT, chat TEXT, mode TEXT NOT NULL, ts REAL NOT NULL,
                PRIMARY KEY(channel, chat)
            );
            CREATE TABLE IF NOT EXISTS cat_mode_override (
                channel TEXT, chat TEXT, enabled INTEGER NOT NULL, ts REAL NOT NULL,
                PRIMARY KEY(channel, chat)
            );
            CREATE INDEX IF NOT EXISTS traces_stage ON traces(stage, ts);
            CREATE TABLE IF NOT EXISTS llm_usage (
                ts REAL NOT NULL, provider TEXT NOT NULL, model TEXT, kind TEXT DEFAULT '',
                prompt_tokens INTEGER, completion_tokens INTEGER,
                cache_hit_tokens INTEGER, cache_miss_tokens INTEGER
            );
            CREATE INDEX IF NOT EXISTS usage_ts ON llm_usage(ts);
            CREATE TABLE IF NOT EXISTS owner_alerts (
                id INTEGER PRIMARY KEY, ts REAL, channel TEXT, chat TEXT, title TEXT, reason TEXT,
                urgency TEXT, turn_id TEXT, seen INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS corrections (
                channel TEXT, chat TEXT, ts REAL, incoming TEXT, draft TEXT, final TEXT
            );
            CREATE TABLE IF NOT EXISTS attention (
                channel TEXT, chat TEXT, id TEXT, due REAL, PRIMARY KEY(channel,chat,id)
            );
            CREATE TABLE IF NOT EXISTS impressions (
                channel TEXT, chat TEXT, text TEXT, samples INTEGER, ts REAL,
                PRIMARY KEY(channel, chat)
            );
            CREATE TABLE IF NOT EXISTS conversation_summaries (
                channel TEXT, chat TEXT, text TEXT, through_ts REAL, through_rowid INTEGER,
                PRIMARY KEY(channel, chat)
            );
            CREATE TABLE IF NOT EXISTS image_jobs (ts REAL PRIMARY KEY, state TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS blocked_chats (
                channel TEXT, chat TEXT, title TEXT, ts REAL, PRIMARY KEY(channel, chat)
            );
            CREATE TABLE IF NOT EXISTS blocked_messages (
                channel TEXT, chat TEXT, id TEXT, ts REAL, payload TEXT,
                PRIMARY KEY(channel, chat, id)
            );
        """)
        self._migrate()
        self._blocked: set[Chat] = {(c, k) for c, k in self.db.execute("SELECT channel, chat FROM blocked_chats")}

    def _migrate(self):
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(turns)")}
        for name, kind in (("strength", "INTEGER DEFAULT 0"),
                           ("tone", "TEXT DEFAULT 'neutral'"),
                           ("cue", "TEXT DEFAULT ''"),
                           ("turn_id", "TEXT DEFAULT ''")):
            if name not in columns:
                self.db.execute(f"ALTER TABLE turns ADD COLUMN {name} {kind}")
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(impressions)")}
        if "through_rowid" not in columns:
            self.db.execute("ALTER TABLE impressions ADD COLUMN through_rowid INTEGER DEFAULT 0")
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(attention)")}
        if "running" not in columns:
            self.db.execute("ALTER TABLE attention ADD COLUMN running INTEGER NOT NULL DEFAULT 0")
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(image_jobs)")}
        if "state" not in columns:
            self.db.execute("ALTER TABLE image_jobs ADD COLUMN state TEXT NOT NULL DEFAULT 'generated'")
        self.db.commit()

    def add(self, msg: Message) -> bool:
        if msg.key in self._blocked:
            return False
        with self.db:
            cursor = self.db.execute("INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?)",
                                     (*msg.key, msg.msg_id, msg.ts, json.dumps(asdict(msg), ensure_ascii=False)))
        return cursor.rowcount == 1

    # -- blacklist: chats it never talks in and never looks at ------------------------------
    def blocked(self, key: Chat) -> bool:
        return tuple(key) in self._blocked

    def blocked_chats(self) -> list[dict]:
        return [{"channel": c, "chat": k, "title": t or k, "ts": ts} for c, k, t, ts in self.db.execute(
            "SELECT channel, chat, title, ts FROM blocked_chats ORDER BY ts DESC")]

    def block(self, key: Chat, title: str = "") -> int:
        """Blacklist a chat. Its stored messages move to blocked_messages, out of every view the
        agent has (history, search, memory, initiative); new ones are not stored. Returns how
        many messages were moved."""
        key = tuple(key)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO blocked_chats VALUES (?,?,?,?)", (*key, title, time.time()))
            self.db.execute("INSERT OR IGNORE INTO blocked_messages SELECT channel, chat, id, ts, payload "
                            "FROM messages WHERE channel=? AND chat=?", key)
            moved = self.db.execute("DELETE FROM messages WHERE channel=? AND chat=?", key).rowcount
            for table in ("attention", "previews", "relevance"):
                self.db.execute(f"DELETE FROM {table} WHERE channel=? AND chat=?", key)
        self._blocked.add(key)
        return moved

    def unblock(self, key: Chat) -> int:
        """Undo block(): the messages come back where they were."""
        key = tuple(key)
        with self.db:
            self.db.execute("DELETE FROM blocked_chats WHERE channel=? AND chat=?", key)
            self.db.execute("INSERT OR IGNORE INTO messages SELECT channel, chat, id, ts, payload "
                            "FROM blocked_messages WHERE channel=? AND chat=?", key)
            moved = self.db.execute("DELETE FROM blocked_messages WHERE channel=? AND chat=?", key).rowcount
        self._blocked.discard(key)
        return moved

    def update_media(self, key: Chat, msg_id: str, media: str, text: str = "") -> bool:
        """Attach a picture that became readable after the message was stored."""
        row = self.db.execute("SELECT rowid, payload FROM messages WHERE channel=? AND chat=? AND id=?",
                              (*key, msg_id)).fetchone()
        if not row:
            return False
        data = json.loads(row[1])
        data["media"] = media
        if text:
            data["text"] = text
        with self.db:
            self.db.execute("UPDATE messages SET payload=? WHERE rowid=?",
                            (json.dumps(data, ensure_ascii=False), row[0]))
        if self.on_media_update:
            try:
                self.on_media_update(key, msg_id)
            except Exception:  # a listener must not break the channel's write
                pass
        return True

    def preview(self, message: Message):
        with self.db:
            self.db.execute("INSERT INTO previews VALUES (?,?,?)",
                            (*message.key, json.dumps(asdict(message), ensure_ascii=False)))

    def preview_history(self, key: Chat, limit: int) -> list[Message]:
        rows = self.db.execute("SELECT payload FROM previews WHERE channel=? AND chat=? ORDER BY rowid DESC LIMIT ?",
                               (*key, limit))
        return [Message(**json.loads(row[0])) for row in reversed(list(rows))]

    def recent(self, key: Chat, limit: int, through: Message | None = None) -> list[Message]:
        sql = "SELECT payload FROM messages WHERE channel=? AND chat=?"
        params: tuple = key
        if through is not None:
            sql += " AND (ts,rowid) <= (?, coalesce((SELECT rowid FROM messages WHERE channel=? AND chat=? AND id=?), 9223372036854775807))"
            params += (through.ts, *key, through.msg_id)
        rows = self.db.execute(sql + " ORDER BY ts DESC,rowid DESC LIMIT ?", (*params, max(0, limit)))
        return [Message(**json.loads(row[0])) for row in reversed(list(rows))]

    def turn(self, key: Chat, focus: str, action: str, outcome: str, preview: bool,
             strength: int = 0, tone: str = "neutral", cue: str = "", turn_id: str = ""):
        with self.db:
            self.db.execute("INSERT INTO turns VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (*key, time.time(), focus, action, outcome, preview,
                             strength, tone, cue, turn_id))

    def trace(self, turn_id: str, key: Chat, stage: str, payload: dict):
        """Store one step of a turn's decision chain for the web dashboard."""
        if not turn_id:
            return
        text = json.dumps(payload, ensure_ascii=False, default=str)
        if len(text) > 500_000:
            text = json.dumps({"_truncated": True, "preview": text[:500_000]}, ensure_ascii=False)
        with self.db:
            self.db.execute("INSERT INTO traces VALUES (?,?,?,?,?,?)",
                            (turn_id, *key, time.time(), stage, text))

    def record_usage(self, provider: str, model: str, *, kind: str = "",
                     prompt: int | None = None, completion: int | None = None,
                     cache_hit: int | None = None, cache_miss: int | None = None):
        """One model call: which API answered (after fallback), and its token counts if reported."""
        with self.db:
            self.db.execute(
                "INSERT INTO llm_usage (ts, provider, model, kind, prompt_tokens, completion_tokens,"
                " cache_hit_tokens, cache_miss_tokens) VALUES (?,?,?,?,?,?,?,?)",
                (time.time(), provider, model or "", kind, prompt, completion, cache_hit, cache_miss))

    def usage_summary(self, since: float) -> list[dict]:
        """Calls and tokens grouped by the API/model that actually answered."""
        rows = self.db.execute(
            "SELECT provider, model, count(*) AS calls,"
            " sum(coalesce(prompt_tokens, 0)) AS prompt,"
            " sum(coalesce(completion_tokens, 0)) AS completion,"
            " sum(coalesce(cache_hit_tokens, 0)) AS hit,"
            " sum(coalesce(cache_miss_tokens, 0)) AS miss,"
            " sum(CASE WHEN prompt_tokens IS NULL THEN 1 ELSE 0 END) AS quiet"
            " FROM llm_usage WHERE ts >= ? GROUP BY provider, model"
            " ORDER BY prompt DESC, calls DESC", (since,)).fetchall()
        keys = ("provider", "model", "calls", "prompt", "completion", "hit", "miss", "quiet")
        return [dict(zip(keys, row)) for row in rows]

    def fail_turn(self, turn_id: str, key: Chat, error: Exception, *, sent: int = 0,
                  action: str = "", code: str = "", draft: str = "", sent_chunks: int = 0):
        """Record the error and its terminal state as one transaction."""
        if not turn_id:
            return
        detail = {"type": type(error).__name__, "message": str(error)[:1000],
                  "code": code, "draft": draft, "sent_chunks": sent_chunks}
        status = ("delivery_unknown" if code == "unconfirmed" else "partial" if sent or sent_chunks
                  else "blocked" if code else "error")
        end = {"status": status, "action": action, "sent": sent}
        with self.db:
            self.db.executemany("INSERT INTO traces VALUES (?,?,?,?,?,?)", [
                (turn_id, *key, time.time(), "error", json.dumps(detail, ensure_ascii=False)),
                (turn_id, *key, time.time(), "turn_end", json.dumps(end, ensure_ascii=False)),
            ])

    def traces(self, turn_id: str) -> list[dict]:
        rows = self.db.execute("SELECT ts, stage, payload FROM traces WHERE turn_id=? ORDER BY rowid",
                               (turn_id,)).fetchall()
        result = []
        for ts, stage, payload in rows:
            try:
                data = json.loads(payload)
            except (TypeError, json.JSONDecodeError):
                data = {"raw": payload}
            result.append({"ts": ts, "stage": stage, "payload": data})
        return result

    def alert_owner(self, key: Chat, title: str, reason: str, urgency: str, turn_id: str = "") -> int:
        with self.db:
            cur = self.db.execute("INSERT INTO owner_alerts(ts, channel, chat, title, reason, urgency, turn_id) "
                                  "VALUES (?,?,?,?,?,?,?)", (time.time(), *key, title, reason[:300], urgency, turn_id))
        return cur.lastrowid

    def owner_alerts(self, unseen_only: bool = True, limit: int = 20) -> list[dict]:
        rows = self.db.execute(
            "SELECT id, ts, channel, chat, title, reason, urgency, turn_id, seen FROM owner_alerts "
            + ("WHERE seen=0 " if unseen_only else "") + "ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        keys = ("id", "ts", "channel", "chat", "title", "reason", "urgency", "turn_id", "seen")
        return [dict(zip(keys, r)) for r in rows]

    def ack_alert(self, alert_id: int | None = None):
        with self.db:
            if alert_id is None:
                self.db.execute("UPDATE owner_alerts SET seen=1")
            else:
                self.db.execute("UPDATE owner_alerts SET seen=1 WHERE id=?", (alert_id,))

    def recent_errors(self, limit: int = 5, since: float = 0) -> list[dict]:
        rows = self.db.execute(
            "SELECT ts, channel, chat, turn_id, payload FROM traces WHERE stage='error' AND ts>=? "
            "ORDER BY ts DESC LIMIT ?", (since, max(0, limit))).fetchall()
        result = []
        for ts, channel, chat, turn_id, payload in rows:
            try:
                data = json.loads(payload)
            except (TypeError, json.JSONDecodeError):
                data = {}
            result.append({"ts": ts, "channel": channel, "chat": chat, "turn_id": turn_id,
                           "type": data.get("type", ""), "message": str(data.get("message", ""))[:300]})
        return result

    def latest_turn_id(self, key: Chat) -> str:
        row = self.db.execute(
            "SELECT turn_id FROM turns WHERE channel=? AND chat=? AND turn_id!='' "
            "ORDER BY rowid DESC LIMIT 1", key).fetchone()
        return row[0] if row else ""

    def latest_trace_turn(self, key: Chat) -> str:
        row = self.db.execute(
            "SELECT turn_id FROM traces WHERE channel=? AND chat=? ORDER BY rowid DESC LIMIT 1",
            key).fetchone()
        return row[0] if row else ""

    # Sandboxes, the chat bridge and note-to-self chats are not conversations
    # with another person, so they never feed style or relationship memory.
    SYNTHETIC = ("api", "console", "web")
    SELF_CHATS = ("filehelper",)

    def style_history(self, limit: int = 1600) -> list[Message]:
        marks = ",".join("?" * len(self.SYNTHETIC))
        selves = ",".join("?" * len(self.SELF_CHATS))
        rows = self.db.execute(
            f"SELECT payload FROM messages WHERE channel NOT IN ({marks}) AND chat NOT IN ({selves}) "
            "ORDER BY ts DESC, rowid DESC LIMIT ?",
            (*self.SYNTHETIC, *self.SELF_CHATS, max(0, limit))).fetchall()
        return [Message(**json.loads(row[0])) for row in reversed(rows)]

    def version(self) -> int:
        """Cheap change marker for caches derived from `messages`."""
        return self.db.execute("SELECT COALESCE(MAX(rowid), 0) FROM messages").fetchone()[0]

    def queue_attention(self, message: Message, due: float, *, running: bool = False):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO attention (channel,chat,id,due,running) VALUES (?,?,?,?,?)",
                            (*message.key, message.msg_id, due, running))

    def attention_messages(self, key: Chat | None = None, *, include_holds: bool = False,
                           include_running: bool = False):
        # A negative due time is a takeover hold, with abs(due) its timeout.
        where = ["1" if include_holds else "due>=0"]
        if not include_running:
            where.append("running=0")
        if key:
            where.append("channel=? AND chat=?")
        sql = ("SELECT payload, due FROM attention JOIN messages USING(channel,chat,id) WHERE "
               + " AND ".join(where) + " ORDER BY ts,messages.rowid")
        return [(Message(**json.loads(payload)), due)
                for payload, due in self.db.execute(sql, key or ())]

    def reply_is_running(self, message: Message) -> bool:
        return self.db.execute(
            "SELECT 1 FROM attention WHERE channel=? AND chat=? AND id=? AND running=1",
            (*message.key, message.msg_id)).fetchone() is not None

    def prune_attention(self, older_than: float) -> int:
        """Drop queued attention for messages older than `older_than` (a timestamp)."""
        with self.db:
            cursor = self.db.execute(
                "DELETE FROM attention WHERE rowid IN (SELECT attention.rowid FROM attention "
                "JOIN messages USING(channel,chat,id) WHERE messages.ts < ?)", (older_than,))
        return cursor.rowcount

    def release_hold(self, m: Message):
        with self.db:
            self.db.execute("DELETE FROM attention WHERE channel=? AND chat=? AND id=? AND due<0",
                            (*m.key, m.msg_id))

    def clear_attention(self, key: Chat, *, keep_holds: bool = False, keep_running: bool = False):
        with self.db:
            self.db.execute("DELETE FROM attention WHERE channel=? AND chat=?" +
                            (" AND due>=0" if keep_holds else "") +
                            (" AND running=0" if keep_running else ""), key)

    def finish_reply(self, messages: list[Message]):
        if not messages or messages[0].channel != "wechat":
            return
        with self.db:
            self.db.executemany(
                "DELETE FROM attention WHERE channel=? AND chat=? AND id=? AND running=1",
                [(*m.key, m.msg_id) for m in messages])

    def set_cat_mode(self, key: Chat, enabled: bool, ts: float | None = None) -> float:
        now = ts or time.time()
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO cat_mode_override VALUES (?,?,?,?)",
                            (*key, enabled, now))
        return now

    def set_send_mode(self, key: Chat, mode: str | None):
        """Per-chat sending: 'auto' (the agent sends itself), 'preview' (owner approves), None (follow global)."""
        with self.db:
            if mode is None:
                self.db.execute("DELETE FROM send_mode WHERE channel=? AND chat=?", key)
            else:
                self.db.execute("INSERT OR REPLACE INTO send_mode VALUES (?,?,?,?)", (*key, mode, time.time()))

    def send_mode(self, key: Chat) -> str | None:
        row = self.db.execute("SELECT mode FROM send_mode WHERE channel=? AND chat=?", key).fetchone()
        return row[0] if row else None

    def cat_override(self, key: Chat) -> tuple[bool, float] | None:
        row = self.db.execute("SELECT enabled, ts FROM cat_mode_override WHERE channel=? AND chat=?",
                              key).fetchone()
        return (bool(row[0]), row[1]) if row else None

    def takeover_clock(self, key: Chat) -> float | None:
        row = self.db.execute("SELECT seconds FROM takeover_clock WHERE channel=? AND chat=?", key).fetchone()
        return row[0] if row else None

    def set_takeover_clock(self, key: Chat, seconds: float | None):
        with self.db:
            if seconds is None:
                self.db.execute("DELETE FROM takeover_clock WHERE channel=? AND chat=?", key)
            else:
                self.db.execute("INSERT OR REPLACE INTO takeover_clock VALUES (?,?,?)", (*key, seconds))

    def owner_pause(self, key: Chat, seconds: float):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO owner_pause VALUES (?,?,?)",
                            (*key, time.time() + seconds))

    def owner_paused_until(self, key: Chat) -> float:
        row = self.db.execute("SELECT until FROM owner_pause WHERE channel=? AND chat=? AND until>?",
                              (*key, time.time())).fetchone()
        return row[0] if row else 0.0

    def impression(self, key: Chat) -> dict | None:
        row = self.db.execute("SELECT text, samples, ts, through_rowid FROM impressions WHERE channel=? AND chat=?",
                              key).fetchone()
        return {"text": row[0], "samples": row[1], "ts": row[2], "through_rowid": row[3]} if row else None

    def reflection_progress(self, key: Chat, since: int = 0):
        return self.db.execute(
            "SELECT count(*), coalesce(max(rowid),0) FROM messages WHERE channel=? AND chat=? AND rowid>? "
            "AND NOT json_extract(payload,'$.by_agent') AND json_extract(payload,'$.kind')='text'",
            (*key, since)).fetchone()

    def save_impression(self, key: Chat, text: str, samples: int, through_rowid: int = 0):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO impressions (channel,chat,text,samples,ts,through_rowid) VALUES (?,?,?,?,?,?)",
                            (*key, text, samples, time.time(), through_rowid))

    def add_correction(self, key: Chat, incoming: str, draft: str, final: str):
        """The owner rewrote an agent draft before sending it: a direct style signal."""
        with self.db:
            self.db.execute("INSERT INTO corrections VALUES (?,?,?,?,?,?)",
                            (*key, time.time(), incoming[:500], draft[:500], final[:500]))

    def corrections(self, key: Chat, limit: int = 4) -> list[dict]:
        rows = self.db.execute(
            "SELECT ts, incoming, draft, final FROM corrections WHERE channel=? AND chat=? "
            "ORDER BY rowid DESC LIMIT ?", (*key, max(0, limit))).fetchall()
        return [{"ts": ts, "incoming": incoming, "draft": draft, "owner_sent": final}
                for ts, incoming, draft, final in reversed(rows)]

    def chats(self) -> list[Chat]:
        marks = ",".join("?" * len(self.SYNTHETIC))
        selves = ",".join("?" * len(self.SELF_CHATS))
        return [tuple(r) for r in self.db.execute(
            f"SELECT DISTINCT channel, chat FROM messages WHERE channel NOT IN ({marks}) "
            f"AND chat NOT IN ({selves})", (*self.SYNTHETIC, *self.SELF_CHATS))]

    def log_relevance(self, message: Message, relevance):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO relevance VALUES (?,?,?,?,?,?,?,?,?)",
                (*message.key, message.msg_id, time.time(), float(relevance.score),
                 int(bool(relevance.wake)), relevance.mode,
                 json.dumps(list(relevance.reasons), ensure_ascii=False),
                 json.dumps(relevance.features, ensure_ascii=False, default=str)))

    def relevance(self, key: Chat, limit: int = 40) -> list[dict]:
        rows = self.db.execute(
            "SELECT msg_id, ts, score, wake, mode, reasons, features FROM relevance "
            "WHERE channel=? AND chat=? ORDER BY ts DESC LIMIT ?",
            (*key, max(0, limit))).fetchall()
        result = []
        for msg_id, ts, score, wake, mode, reasons, features in reversed(rows):
            result.append({
                "msg_id": msg_id, "ts": ts, "score": score, "wake": bool(wake),
                "mode": mode,
                "reasons": json.loads(reasons) if reasons else [],
                "features": json.loads(features) if features else {},
            })
        return result

    def last_turn(self, key: Chat, preview: bool) -> dict:
        row = self.db.execute("""SELECT ts,focus,action,outcome FROM turns WHERE channel=? AND chat=?
                                 AND preview=? ORDER BY rowid DESC LIMIT 1""", (*key, preview)).fetchone()
        return dict(zip(("ts", "focus_id", "action", "outcome"), row)) if row else {}

    def mute(self, key: Chat, until: float):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO takeover VALUES (?,?,?)", (*key, until))

    def muted_until(self, key: Chat) -> float:
        row = self.db.execute("SELECT until FROM takeover WHERE channel=? AND chat=? AND until>?",
                              (*key, time.time())).fetchone()
        return row[0] if row else 0.0

    def unmute(self, key: Chat):
        with self.db:
            self.db.execute("DELETE FROM takeover WHERE channel=? AND chat=?", key)

    def get_preview(self, key: Chat, msg_id: str) -> Message | None:
        for row in self.db.execute("SELECT payload FROM previews WHERE channel=? AND chat=?", key):
            message = Message(**json.loads(row[0]))
            if message.msg_id == msg_id:
                return message
        return None

    def delete_preview(self, key: Chat, msg_id: str | None = None):
        """Remove one preview by message id, or all previews of the chat."""
        with self.db:
            if msg_id is None:
                self.db.execute("DELETE FROM previews WHERE channel=? AND chat=?", key)
            else:
                self.db.execute("DELETE FROM previews WHERE channel=? AND chat=? "
                                "AND json_extract(payload, '$.msg_id')=?", (*key, msg_id))

    def muted(self, key: Chat) -> bool:
        return bool(self.db.execute("SELECT 1 FROM takeover WHERE channel=? AND chat=? AND until>?",
                                    (*key, time.time())).fetchone())

    def last_visit(self, topic: str) -> float:
        return self.db.execute("SELECT MAX(ts) FROM visits WHERE topic=?", (topic,)).fetchone()[0] or 0

    def visits_since(self, since: float) -> int:
        return self.db.execute("SELECT COUNT(*) FROM visits WHERE ts>=?", (since,)).fetchone()[0]

    def begin_visit(self, topic: str):
        with self.db:
            self.db.execute("INSERT INTO visits VALUES (?,?)", (topic, time.time()))

    def finding(self, topic: str) -> dict | None:
        row = self.db.execute("SELECT payload FROM findings WHERE topic=?", (topic,)).fetchone()
        return json.loads(row[0]) if row else None

    def save_finding(self, topic: str, finding: dict):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO findings VALUES (?,?,?)",
                            (topic, time.time(), json.dumps(finding, ensure_ascii=False)))

    def moment(self, key: Chat, preview: bool) -> str:
        row = self.db.execute("SELECT ts,tone FROM moments WHERE channel=? AND chat=? AND preview=?",
                              (*key, preview)).fetchone()
        return row[1] if row and time.time() - row[0] < 1800 else "neutral"

    def observe_tone(self, key: Chat, preview: bool, tone: str):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO moments VALUES (?,?,?,?,?)",
                            (*key, preview, time.time(), tone))
