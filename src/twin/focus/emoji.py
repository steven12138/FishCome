"""The agent's sticker stash, stocked the way a person's is: from the chats.

Three ways in, nothing from the web:
* received — every sticker someone sent in any chat I'm in (described by vision on arrival);
  how often and where I saw it is kept, a sticker the groups keep using is a good one;
* kept     — a sticker or group picture I chose to save (save_meme), with my own note on when
  it fits ("偷图");
* drawn    — pictures I drew myself (draw_meme).

Picking is by meaning (the local embedding model over description + note) with the plain
character overlap as a fallback. Which one to send is the model's call: the state shows the few
that fit the moment by number, send_meme(query=…) takes the best fit for its own words.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from pathlib import Path

SOURCES = {"received": "群里收的", "kept": "收藏的", "drawn": "自己画的"}
REST = 6 * 3600         # one I sent recently stays out of automatic picks for a while


def _grams(text: str) -> Counter:
    s = "".join(text.split()).casefold()
    return Counter(s[i:i + 2] for i in range(len(s) - 1)) + Counter(s)


def sendable(path: Path) -> Path | None:
    """The sticker as it came if we kept it; otherwise the still only if it is one frame
    (the recognition copy of an animated sticker is a strip of frames side by side)."""
    md5 = path.stem.removesuffix("_w")
    for ext in (".gif", ".png", ".webp", ".jpg"):
        original = path.with_name(f"{md5}_orig{ext}")
        if original.is_file():
            return original
    try:
        from PIL import Image
        with Image.open(path) as image:
            width, height = image.size
        return path if width <= 2.2 * height else None
    except (OSError, ValueError):
        return None


def _file_key(path: Path) -> str:
    return path.stem.removesuffix("_w").split("_orig")[0]


class Shelf:
    def __init__(self, store, media_dir: Path, embedder=None):
        self.store = store
        self.media_dir = media_dir
        self.embedder = embedder
        with store.db:
            store.db.executescript("""
                CREATE TABLE IF NOT EXISTS meme_shelf (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, file TEXT UNIQUE NOT NULL, path TEXT NOT NULL,
                    description TEXT DEFAULT '', note TEXT DEFAULT '', source TEXT DEFAULT 'received',
                    chats TEXT DEFAULT '[]', seen INTEGER DEFAULT 0, uses INTEGER DEFAULT 0,
                    last_used REAL DEFAULT 0, added REAL);
                CREATE TABLE IF NOT EXISTS meme_shelf_state (k TEXT PRIMARY KEY, v TEXT);
            """)

    # -- stocking --------------------------------------------------------------------------
    def _state(self, k: str, default: str = "0") -> str:
        row = self.store.db.execute("SELECT v FROM meme_shelf_state WHERE k=?", (k,)).fetchone()
        return row[0] if row else default

    def _upsert(self, path: Path, description: str, source: str, chat: str = "", note: str = "",
                count: bool = True) -> int:
        file = _file_key(path)
        row = self.store.db.execute("SELECT id, chats, description, source, note FROM meme_shelf WHERE file=?",
                                    (file,)).fetchone()
        if row is None:
            self.store.db.execute(
                "INSERT INTO meme_shelf (file, path, description, note, source, chats, seen, added) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (file, str(path), description[:400], note[:200], source, json.dumps([chat] if chat else [],
                 ensure_ascii=False), int(count), time.time()))
            return self.store.db.execute("SELECT id FROM meme_shelf WHERE file=?", (file,)).fetchone()[0]
        meme_id, chats, old_description, old_source, old_note = row
        chats = json.loads(chats or "[]")
        if chat and chat not in chats:
            chats = (chats + [chat])[-6:]
        # A deliberate keep or a drawing outranks "just seen it around".
        rank = {"received": 0, "kept": 1, "drawn": 2}
        source = source if rank.get(source, 0) > rank.get(old_source, 0) else old_source
        self.store.db.execute(
            "UPDATE meme_shelf SET path=?, description=?, note=?, source=?, chats=?, seen=seen+? WHERE id=?",
            (str(path), old_description or description[:400], note[:200] or old_note, source,
             json.dumps(chats, ensure_ascii=False), int(count), meme_id))
        return meme_id

    def stock(self) -> int:
        """Take in stickers that arrived since last time, and my drawings. Cheap: rows after a cursor."""
        cursor = int(self._state("messages_rowid"))
        rows = self.store.db.execute(
            "SELECT rowid, chat, payload FROM messages WHERE rowid > ? "
            "AND json_extract(payload,'$.kind')='sticker' ORDER BY rowid LIMIT 2000", (cursor,)).fetchall()
        added = 0
        with self.store.db:
            for rowid, chat, payload in rows:
                cursor = rowid
                data = json.loads(payload)
                path = Path(data.get("media") or "")
                if (data.get("outgoing") or not data.get("text") or path.parent != self.media_dir
                        or not path.is_file()):
                    continue
                send = sendable(path)
                if send is None:
                    continue
                self._upsert(send, data["text"], "received", data.get("chat_title") or chat)
                added += 1
            for path, concept, mood in self.store.db.execute(
                    "SELECT path, concept, mood FROM focus_memes").fetchall() if self._has("focus_memes") else []:
                image = Path(path)
                if image.is_file() and not self.store.db.execute(
                        "SELECT 1 FROM meme_shelf WHERE file=?", (_file_key(image),)).fetchone():
                    self._upsert(image, concept or "", "drawn", note=mood or "", count=False)
                    added += 1
            self.store.db.execute("INSERT OR REPLACE INTO meme_shelf_state VALUES ('messages_rowid', ?)",
                                  (str(cursor),))
        return added

    def _has(self, table: str) -> bool:
        return bool(self.store.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                          (table,)).fetchone())

    async def refresh(self):
        """Stock up, then keep the meaning index in step (the model loads in a worker thread)."""
        self.stock()
        if self.embedder is not None:
            await self.embedder.sync("meme", [(str(m["id"]), self._text(m)) for m in self.all()])

    def keep(self, path: Path, description: str, note: str = "", chat: str = "") -> int:
        with self.store.db:
            return self._upsert(path, description, "kept", chat, note, count=False)

    def drew(self, path: Path, concept: str, mood: str = "") -> int:
        with self.store.db:
            return self._upsert(path, concept, "drawn", note=mood, count=False)

    # -- looking ----------------------------------------------------------------------------
    @staticmethod
    def _text(m: dict) -> str:
        return " ".join(x for x in (m["description"], m["note"]) if x)

    def all(self) -> list[dict]:
        rows = self.store.db.execute(
            "SELECT id, path, description, note, source, chats, seen, uses, last_used FROM meme_shelf").fetchall()
        out = []
        for meme_id, path, description, note, source, chats, seen, uses, last_used in rows:
            if not Path(path).is_file():
                continue
            out.append({"id": meme_id, "path": path, "description": description or "", "note": note or "",
                        "source": source, "chats": json.loads(chats or "[]"), "seen": seen or 0,
                        "uses": uses or 0, "last_used": last_used or 0})
        return out

    def get(self, meme_id: int) -> dict | None:
        return next((m for m in self.all() if m["id"] == meme_id), None)

    def search(self, cue: str, limit: int = 6, *, fresh: bool = True) -> list[dict]:
        """Best fits for the cue by meaning (or shared characters when the model isn't loaded);
        among close fits, ones the groups use a lot and ones I kept on purpose come first."""
        items = self.all()
        if not items or not cue.strip():
            return []
        semantic = {}
        if self.embedder is not None:
            try:
                semantic = self.embedder.similarity("meme", cue)
            except Exception:
                semantic = {}
        want = _grams(cue)
        size = max(1, sum(want.values()))
        now = time.time()
        scored = []
        for m in items:
            if fresh and now - m["last_used"] < REST:
                continue
            lexical = min(1.0, sum((want & _grams(self._text(m))).values()) / size * 1.5)
            fit = max(semantic.get(str(m["id"]), 0.0), lexical)
            if fit < 0.25:
                continue
            bonus = min(0.1, 0.02 * (m["seen"] - 1)) + (0.05 if m["source"] != "received" else 0)
            scored.append((fit + bonus, m))
        scored.sort(key=lambda s: s[0], reverse=True)
        return [{**m, "fit": round(score, 2)} for score, m in scored[:limit]]

    def used(self, meme_id: int):
        with self.store.db:
            self.store.db.execute("UPDATE meme_shelf SET uses=uses+1, last_used=? WHERE id=?",
                                  (time.time(), meme_id))

    def count(self) -> int:
        return self.store.db.execute("SELECT count(*) FROM meme_shelf").fetchone()[0]

    @staticmethod
    def line(m: dict) -> str:
        tag = SOURCES.get(m["source"], m["source"])
        if m["source"] == "received" and m["seen"] > 1:
            tag += f"·见过{m['seen']}次"
        note = f"（{m['note']}）" if m["note"] else ""
        used = f"，用过{m['uses']}次" if m["uses"] else ""
        return f"#{m['id']} [{tag}] {m['description'][:60]}{note}{used}"
