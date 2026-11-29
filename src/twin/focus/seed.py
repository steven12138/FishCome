"""The agent's own self, portable: what makes it *this* agent beyond config.toml.

config.toml carries the persona text and every setting. A few parts of the self grow in the
database instead — rules it was given about itself, what it knows, what it's into lately. This
file moves exactly those, and nothing about anyone else:

* blocks    — memory blocks about myself (scope ``self``) and the owner's standing rules for me
              (``person:<owner id>``); other people's and chats' rules stay home;
* memories  — my interests and how I'd describe myself right now (kinds interest / self_now / trait);
* knowledge — my personal knowledge table (what I know, how well, where from).

No messages, no person profiles, no episodes or diary (they are about other people).

``apply`` runs at start-up with ``<profile>/seed.json`` (the copy that ships with the repo) and only
adds what is missing (an existing block, memory or topic is left as it is), once per seed content.
``export`` writes ``<profile>/seed.export.json``, which is git-ignored: it holds real names and ids,
so a de-identified copy goes into seed.json by hand.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from pathlib import Path

log = logging.getLogger(__name__)

SEED_FILE = "seed.json"
EXPORT_FILE = "seed.export.json"
MEMORY_KINDS = ("interest", "self_now", "trait")
KNOWLEDGE_COLS = ("topic", "domain", "familiarity", "understanding", "source", "confidence", "interest",
                  "encounters", "last_encountered", "updated")


def export(store, cfg) -> dict:
    db = store.db
    scopes = ["self", *(f"person:{owner}" for owner in cfg.agent.owner_ids)]
    marks = ",".join("?" * len(scopes))
    blocks = [{"scope": s, "label": l, "text": t} for s, l, t in db.execute(
        f"SELECT scope, label, text FROM focus_blocks WHERE scope IN ({marks}) AND text != '' "
        "ORDER BY scope, label", scopes)]
    kinds = ",".join("?" * len(MEMORY_KINDS))
    memories = [{"kind": k, "text": t, "importance": i} for k, t, i in db.execute(
        f"SELECT kind, text, importance FROM focus_memory WHERE kind IN ({kinds}) ORDER BY kind, ts",
        MEMORY_KINDS)]
    knowledge = [dict(zip(KNOWLEDGE_COLS, row)) for row in db.execute(
        f"SELECT {', '.join(KNOWLEDGE_COLS)} FROM focus_knowledge ORDER BY topic")]
    return {"version": 1, "exported": time.strftime("%Y-%m-%d %H:%M"), "blocks": blocks,
            "memories": memories, "knowledge": knowledge}


def write(store, cfg) -> Path:
    path = cfg.root / EXPORT_FILE
    path.write_text(json.dumps(export(store, cfg), ensure_ascii=False, indent=2) + "\n")
    return path


def apply(store, path: Path) -> int:
    """Add what the seed has and this database lacks. Needs the focus memory tables to exist."""
    if not path.is_file():
        return 0
    raw = path.read_bytes()
    mark = "seed:" + hashlib.sha1(raw).hexdigest()[:16]
    db = store.db
    if db.execute("SELECT 1 FROM focus_migrations WHERE id=?", (mark,)).fetchone():
        return 0
    data = json.loads(raw)
    added = 0
    now = time.time()
    with db:
        for b in data.get("blocks", []):
            cur = db.execute("INSERT OR IGNORE INTO focus_blocks (scope, label, text, updated, by) "
                             "VALUES (?,?,?,?,'seed')", (b["scope"], b["label"], b["text"], now))
            added += cur.rowcount
        for m in data.get("memories", []):
            if db.execute("SELECT 1 FROM focus_memory WHERE kind=? AND text=?", (m["kind"], m["text"])).fetchone():
                continue
            db.execute("INSERT INTO focus_memory (ts, kind, chat, people, text, importance) VALUES (?,?,?,?,?,?)",
                       (now, m["kind"], "", "[]", m["text"], m.get("importance") or 3.0))
            added += 1
        for k in data.get("knowledge", []):
            row = [k.get(c) for c in KNOWLEDGE_COLS]
            cur = db.execute(f"INSERT OR IGNORE INTO focus_knowledge ({', '.join(KNOWLEDGE_COLS)}) "
                             f"VALUES ({', '.join('?' * len(KNOWLEDGE_COLS))})", row)
            added += cur.rowcount
        db.execute("INSERT INTO focus_migrations VALUES (?, ?)", (mark, now))
    if added:
        log.info("seed: %d item(s) from %s", added, path.name)
    return added
