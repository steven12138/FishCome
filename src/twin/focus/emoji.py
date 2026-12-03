"""The agent's sticker stash, stocked the way a person's is: from the chats.

Three ways in, nothing from the web:
* received — every sticker someone sent in any chat I'm in (described by vision on arrival);
  how often and where I saw it is kept, a sticker the groups keep using is a good one;
* kept     — a sticker or group picture I chose to save (save_meme), with my own note on when
  it fits ("偷图");
* drawn    — pictures I drew myself (draw_meme).

Two ways to send, like a person: a quick one from the stickers I know (the state lists the usual
ones and a few that fit the last lines, each with its "when to use" note, by number), or a slow one —
browse_memes opens the panel as a numbered contact sheet the main loop looks at, page by page.
"When to use" is written by the background model from the chat around each time a sticker was sent;
the owner's own notes are kept. attach_emoji with a feeling (no time to browse mid-reply) lets the
background model pick from a contact sheet of candidates.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import Counter
from pathlib import Path

log = logging.getLogger(__name__)

SOURCES = {"received": "群里收的", "kept": "收藏的", "drawn": "自己画的"}
REST = 6 * 3600         # one I sent recently stays out of automatic picks for a while
# Who wrote a sticker's "when to use" note: '' none yet (or only a drawing's mood word), 'ai' the
# background model from how people used it, 'self' the agent when it kept it, 'owner' the console.
# Only 'owner' is never overwritten: notes written while keeping one carried the moment's in-jokes
# ("被'奶鱼'这类外号调侃时") instead of a use, so the background pass rewrites those too.
NOTE_PROMPT = """你在整理自己的表情包收藏。每张表情给出：编号、画面描述、来源，以及它在聊天里被发出来时前后的几句话（“→”那行就是这张表情）。
为每张写一句“什么时候用”：适合接什么样的话、表达什么态度或情绪，比如“被调侃时装傻”“群友说了离谱的事，表示震惊无语”。
- 先看大家实际拿它接了什么话、表达了什么；没有上下文就按画面判断。上下文只是例子，要写的是这类场合，不是那一次的具体事。
- 一句话，30 字以内，写场合和语气，不要复述画面；带上大家这种时候会说的词（比如 笑死、难绷、绷不住、离谱、抽象、无语、破防、典），方便以后按这些词找到它。
- 别写人名、外号（包括别人给我起的）、某个群的私梗；有“已有备注”的，好的意思留下，把私梗、外号去掉。
- 不适合随便发的（色情、恶心、攻击性强）写“别用”并说原因。
只输出 JSON 对象：{"编号": "什么时候用", ...}"""
CHOOSE_PROMPT = """你要在聊天里发一张表情包。下面是想表达的意思、刚才的聊天，和手边的候选（编号 · 什么时候用 · 画面）；
有拼图的话，图里每一格就是一张候选，左上角是编号，以图上看到的为准，文字描述可能不准。
挑一张最能接住这一刻的：主要看表情本身的神态和“什么时候用”合不合这次要表达的反应；画的是不是自己无所谓，不加分。
别人点名要某种表情（比如“来点最难绷的”），就挑最符合那种感觉的。都不贴就输出 0，别硬塞。
只输出 JSON：{"id": 编号, "why": "一句话"}"""


def _grams(text: str) -> Counter:
    """Character pairs. Single characters matched everything: a chat calling me 鱼 put my own
    drawings (蓝色大肥鱼…) at the top of every suggestion list."""
    s = "".join(text.split()).casefold()
    return Counter(s[i:i + 2] for i in range(len(s) - 1))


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
            columns = {row[1] for row in store.db.execute("PRAGMA table_info(meme_shelf)")}
            if "note_by" not in columns:
                store.db.execute("ALTER TABLE meme_shelf ADD COLUMN note_by TEXT DEFAULT ''")
                store.db.execute("UPDATE meme_shelf SET note_by='self' WHERE source='kept' AND note != ''")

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
            meme_id = self._upsert(path, description, "kept", chat, note, count=False)
            if note.strip():
                self.store.db.execute("UPDATE meme_shelf SET note_by='self' WHERE id=?", (meme_id,))
            return meme_id

    def drew(self, path: Path, concept: str, mood: str = "") -> int:
        with self.store.db:
            return self._upsert(path, concept, "drawn", note=mood, count=False)

    # -- looking ----------------------------------------------------------------------------
    @staticmethod
    def _text(m: dict) -> str:
        return " ".join(x for x in (m["note"], m["description"]) if x)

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

    def search(self, cue: str, limit: int = 6, *, fresh: bool = True, floor: float = 0.15) -> list[dict]:
        """Best fits for the cue — the lines I'm reacting to, or the feeling I want to send — by
        meaning, and by shared character pairs weighted by how rare they are on the shelf (a pair in
        every description, like 表达 or 肥鱼, says nothing about which one fits). The "when to use"
        note is part of what is matched. Among close fits, ones the groups use a lot come first."""
        items = self.all()
        if not items or not cue.strip():
            return []
        semantic = {}
        if self.embedder is not None:
            try:
                semantic = self.embedder.similarity("meme", cue)
            except Exception:
                semantic = {}
        texts = {m["id"]: _grams(self._text(m)) for m in items}
        spread = Counter(g for grams in texts.values() for g in grams)
        rarity = {g: 1.0 / n for g, n in spread.items()}
        want = _grams(cue)
        size = sum(rarity.get(g, 0.0) for g in want) or 1.0
        now = time.time()
        scored = []
        for m in items:
            if fresh and now - m["last_used"] < REST:
                continue
            if m["note"].startswith("别用"):
                continue
            shared = sum(rarity[g] for g in want if g in texts[m["id"]])
            lexical = min(1.0, shared / size * 3)
            fit = max(semantic.get(str(m["id"]), 0.0), lexical)
            if fit < floor:
                continue
            bonus = min(0.06, 0.01 * (m["seen"] - 1)) + (0.03 if m["source"] == "kept" else 0)
            scored.append((fit + bonus, m))
        scored.sort(key=lambda s: s[0], reverse=True)
        return [{**m, "fit": round(score, 2)} for score, m in scored[:limit]]

    def palette(self, limit: int = 10, exclude: set[int] | frozenset = frozenset()) -> list[dict]:
        """The stickers I'd reach for without searching: ones with a known use, the groups' and my
        favourites first; ones I just sent rest, ones marked 别用 never come up."""
        now = time.time()
        items = [m for m in self.all() if m["id"] not in exclude and now - m["last_used"] >= REST
                 and not m["note"].startswith("别用")]
        items.sort(key=lambda m: (not m["note"], -(2 * m["uses"] + m["seen"] + (2 if m["source"] == "kept" else 0)),
                                  -m["id"]))
        return items[:limit]

    def used(self, meme_id: int):
        with self.store.db:
            self.store.db.execute("UPDATE meme_shelf SET uses=uses+1, last_used=? WHERE id=?",
                                  (time.time(), meme_id))

    # -- the console ----------------------------------------------------------------------------
    def listing(self) -> list[dict]:
        """Everything on the shelf with when it came in, most used and most seen first."""
        extra = {i: (a, b) for i, a, b in self.store.db.execute("SELECT id, added, note_by FROM meme_shelf")}
        items = [{**m, "added": extra.get(m["id"], (0, ""))[0] or 0, "note_by": extra.get(m["id"], (0, ""))[1] or ""}
                 for m in self.all()]
        return sorted(items, key=lambda m: (-m["uses"], -m["seen"], -m["added"]))

    def set_note(self, meme_id: int, note: str, by: str = "owner") -> bool:
        """A word on when one fits; it is part of what picking matches against."""
        with self.store.db:
            return self.store.db.execute("UPDATE meme_shelf SET note=?, note_by=? WHERE id=?",
                                         (note.strip()[:200], by if note.strip() else "", int(meme_id))).rowcount > 0

    # -- "when to use", from how it was used ---------------------------------------------------
    def contexts(self, meme_id: int, occurrences: int = 3, before: int = 5) -> list[str]:
        """The lines around the last few times this sticker went into a chat, mine included."""
        row = self.store.db.execute("SELECT file FROM meme_shelf WHERE id=?", (int(meme_id),)).fetchone()
        if not row:
            return []
        hits = self.store.db.execute(
            "SELECT channel, chat, ts FROM messages WHERE payload LIKE ? ORDER BY ts DESC LIMIT ?",
            (f"%{row[0]}%", occurrences)).fetchall()
        out = []
        for channel, chat, ts in hits:
            rows = self.store.db.execute(
                "SELECT ts, payload FROM messages WHERE channel=? AND chat=? AND ts <= ? ORDER BY ts DESC LIMIT ?",
                (channel, chat, ts, before + 1)).fetchall()[::-1]
            rows += self.store.db.execute(
                "SELECT ts, payload FROM messages WHERE channel=? AND chat=? AND ts > ? ORDER BY ts LIMIT 1",
                (channel, chat, ts)).fetchall()
            lines = []
            for at, payload in rows:
                data = json.loads(payload)
                who = "我" if data.get("outgoing") else (data.get("sender_name") or "?")
                mark = "→ " if at == ts and data.get("kind") in ("sticker", "image") and row[0] in payload else ""
                text = str(data.get("text") or "").strip() or ("[这张表情]" if mark else "[图片/表情]")
                lines.append(f"{mark}{who}: {text[:80]}")
            title = json.loads(rows[0][1]).get("chat_title", "") if rows else ""
            out.append(f"〔{title}〕\n" + "\n".join(lines))
        return out

    def unnoted(self, limit: int = 6) -> list[dict]:
        """Ones nobody has said when to use yet, the most used and most seen first."""
        ids = {i for (i,) in self.store.db.execute(
            "SELECT id FROM meme_shelf WHERE coalesce(note_by,'') IN ('', 'self')")}
        items = [m for m in self.all() if m["id"] in ids]
        items.sort(key=lambda m: (-m["uses"], -m["seen"]))
        return items[:limit]

    async def annotate(self, llm, items: list[dict], overwrite: bool = False) -> dict[int, str]:
        """One background-model call writes "when to use" for a few stickers from their pictures and
        the chat around them. Notes from the agent or the owner are kept unless `overwrite`."""
        if not items or llm is None:
            return {}
        material = []
        for m in items:
            context = self.contexts(m["id"])
            material.append(f"#{m['id']} [{SOURCES.get(m['source'], m['source'])}] 画面：{m['description'][:200]}"
                            + (f"\n已有备注：{m['note']}" if m.get("note") else "")
                            + (f"\n{chr(10).join(context)}" if context else "\n（没找到它在聊天里出现的地方）"))
        try:
            raw = await asyncio.wait_for(llm.complete(NOTE_PROMPT, "\n\n".join(material)), 90)
            start, end = raw.find("{"), raw.rfind("}")
            notes = json.loads(raw[start:end + 1]) if start >= 0 else {}
        except Exception as error:
            log.info("meme notes failed: %s", error)
            return {}
        done = {}
        guard = "" if overwrite else " AND coalesce(note_by,'') IN ('', 'ai', 'self')"
        with self.store.db:
            for key, note in notes.items():
                try:
                    meme_id = int(str(key).lstrip("#"))
                except ValueError:
                    continue
                note = str(note or "").strip()[:200]
                if note and meme_id in {m["id"] for m in items}:
                    if self.store.db.execute(f"UPDATE meme_shelf SET note=?, note_by='ai' WHERE id=?{guard}",
                                             (note, meme_id)).rowcount:
                        done[meme_id] = note
        return done

    def browse(self, feeling: str = "", page: int = 1, per: int = 24) -> tuple[list[dict], int]:
        """One page of the sticker panel: with a feeling, the closest first and then the rest in the
        usual order; without, the usual order (ones with a known use, favourites first). Returns the
        page and how many pages there are."""
        usual = self.palette(10_000)
        if feeling.strip():
            ranked = self.search(feeling, 10_000, floor=0.0)
            seen = {m["id"] for m in ranked}
            usual = ranked + [m for m in usual if m["id"] not in seen]
        pages = max(1, (len(usual) + per - 1) // per)
        page = min(max(1, page), pages)
        return usual[(page - 1) * per:page * per], pages

    def contact_sheet(self, items: list[dict], cols: int = 6, cell: int = 160) -> Path | None:
        """The candidates as one numbered picture, so the picking model sees the stickers themselves
        (one image instead of two dozen). First frame for animated ones, white behind transparency."""
        try:
            from PIL import Image, ImageDraw, ImageFont
        except ImportError:
            return None
        rows = (len(items) + cols - 1) // cols
        sheet = Image.new("RGB", (cols * cell, rows * cell), "white")
        draw = ImageDraw.Draw(sheet)
        try:
            font = ImageFont.load_default(size=22)
        except (TypeError, OSError):
            font = ImageFont.load_default()
        placed = 0
        for n, m in enumerate(items):
            x, y = (n % cols) * cell, (n // cols) * cell
            try:
                with Image.open(m["path"]) as image:
                    image.seek(0)
                    frame = image.convert("RGBA")
            except (OSError, ValueError, EOFError):
                continue
            frame.thumbnail((cell - 8, cell - 8))
            tile = Image.new("RGB", frame.size, "white")
            tile.paste(frame, mask=frame.getchannel("A"))
            sheet.paste(tile, (x + (cell - tile.width) // 2, y + (cell - tile.height) // 2))
            draw.rectangle((x, y, x + cell - 1, y + cell - 1), outline=(200, 200, 200))
            label = f"#{m['id']}"
            box = draw.textbbox((x + 4, y + 2), label, font=font)
            draw.rectangle((box[0] - 3, box[1] - 2, box[2] + 3, box[3] + 2), fill=(255, 235, 59))
            draw.text((x + 4, y + 2), label, fill="black", font=font)
            placed += 1
        if not placed:
            return None
        folder = self.media_dir.parent / "cache"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"meme_sheet_{time.time_ns()}.jpg"
        sheet.save(path, quality=85)
        return path

    async def choose(self, llm, cue: str, context: list[str], limit: int = 24) -> tuple[dict | None, list[dict], str]:
        """Find, then look and pick: a rough search (meaning and rare shared words) plus the usual
        ones make a list of up to two dozen; the background model gets them as one numbered contact
        sheet with each one's use, reads what I want to say and the last lines, and picks — or says
        none fits. Local text similarity alone could not tell 难绷 from anything."""
        found = self.search(cue, 12, floor=0.05)
        seen = {m["id"] for m in found}
        pool = (found + [m for m in self.palette(limit) if m["id"] not in seen])[:limit]
        if not pool:
            return None, [], "库里没有现在能发的"
        fallback = (found[0] if found else None), found[1:4], ""
        if llm is None:
            return fallback
        prompt = (f"想表达：{cue}\n刚才的聊天：\n" + ("\n".join(context[-6:]) or "（没有）")
                  + "\n\n候选：\n" + "\n".join(self.line(m) for m in pool))
        sheet = self.contact_sheet(pool) if hasattr(llm, "complete_with_images") else None
        try:
            if sheet is not None:
                raw = await asyncio.wait_for(llm.complete_with_images(
                    CHOOSE_PROMPT, prompt, [("候选表情拼图（每格左上角是编号）", sheet)]), 45)
            else:
                raw = await asyncio.wait_for(llm.complete(CHOOSE_PROMPT, prompt), 30)
            data = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
            pick = int(str(data.get("id") or 0).lstrip("#") or 0)
            why = str(data.get("why") or "")[:120]
        except Exception as error:
            log.info("meme pick fell back to search: %s", error)
            return fallback
        finally:
            if sheet is not None:
                sheet.unlink(missing_ok=True)
        if not pick:
            return None, [], why or "候选里没有贴的"
        chosen = next((m for m in pool if m["id"] == pick), None)
        if chosen is None:
            return fallback
        return chosen, [m for m in found if m["id"] != pick][:3], why

    async def annotate_some(self, llm, limit: int = 10) -> int:
        try:
            items = self.unnoted(limit)
            done = await self.annotate(llm, items)
            if items:
                left = self.store.db.execute(
                    "SELECT count(*) FROM meme_shelf WHERE coalesce(note_by,'') IN ('', 'self')").fetchone()[0]
                log.info("meme notes: wrote %d of %d (%d still without one)", len(done), len(items), left)
            return len(done)
        except Exception:
            log.exception("meme notes failed")
            return 0

    def remove(self, meme_id: int) -> int | None:
        """Gone for good: the shelf row, every copy of the picture in data/media (as received, the
        recognition copy, the kept original) and, for a drawing, its record. A chat message that showed
        it is left without its picture. Returns how many files were deleted, None if no such meme."""
        row = self.store.db.execute("SELECT file, path FROM meme_shelf WHERE id=?", (int(meme_id),)).fetchone()
        if row is None:
            return None
        file, path = row
        media = self.media_dir.resolve()
        copies = {Path(path)} | {f for f in media.glob(f"{file}*")
                                 if f.name == file or f.name[len(file)] in "._"}
        deleted = 0
        for copy in copies:
            try:
                copy = copy.resolve()
                if media in copy.parents and copy.is_file():
                    copy.unlink()
                    deleted += 1
            except OSError:
                pass
        with self.store.db:
            self.store.db.execute("DELETE FROM meme_shelf WHERE id=?", (int(meme_id),))
            if self._has("focus_memes"):
                self.store.db.execute("DELETE FROM focus_memes WHERE path=?", (path,))
        return deleted

    def count(self) -> int:
        return self.store.db.execute("SELECT count(*) FROM meme_shelf").fetchone()[0]

    @staticmethod
    def line(m: dict) -> str:
        """One sticker for the state: what it is for first (the note), then what it shows."""
        tag = SOURCES.get(m["source"], m["source"])
        if m["source"] == "received" and m["seen"] > 1:
            tag += f"·群里见过{m['seen']}次"
        if m["uses"]:
            tag += f"·我发过{m['uses']}次"
        picture = m["description"].split("，表达")[0].split("。")[0][:36]
        if m["note"]:
            return f"#{m['id']} {m['note']}（{picture}）[{tag}]"
        return f"#{m['id']} {m['description'][:60]} [{tag}]"
