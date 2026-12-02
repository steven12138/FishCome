"""Read-only access to one account's local databases (full history import).

Keys come from :mod:`wxkit.keys` (the instance's key cache).

Databases are snapshotted (db + -wal) to a private temp dir before reading,
and queried through the `sqlcipher` CLI in JSON mode, so nothing here can
write to WeChat's files.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .errors import NativeError
from .instance import Instance
from .keys import db_salt, derive_key, load_keys, save_keys, scan_keys

MESSAGE_KINDS = {1: "text", 3: "image", 34: "voice", 42: "card", 43: "video", 47: "sticker",
                 48: "location", 49: "app", 50: "call", 10000: "system", 10002: "system"}
ZSTD_MAGIC = bytes.fromhex("28b52ffd")


def decode_content(value, is_blob: bool) -> str:
    """message_content is text, or bytes (hex from the sqlcipher JSON), often zstd-compressed."""
    if value is None:
        return ""
    if not is_blob:
        return str(value)
    raw = bytes.fromhex(value)
    if raw.startswith(ZSTD_MAGIC):
        import zstandard
        raw = zstandard.ZstdDecompressor().decompress(raw, max_output_size=16 * 1024 * 1024)
    return raw.decode("utf-8", errors="replace")


@dataclass
class Snapshot:
    dir: Path

    def close(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)


class WeChatDB:
    def __init__(self, instance: Instance | str | None = None, scratch: Path | None = None,
                 snapshot: bool = True):
        if not isinstance(instance, Instance):
            instance = Instance.parse(instance) if instance in (None, "host") or str(instance).startswith("sandbox:") \
                else Instance.host(instance)
        self.instance = instance
        try:
            storage = instance.storage()
        except NativeError as error:
            raise FileNotFoundError(str(error)) from error
        self.storage = storage
        self.self_id = Instance.owner_of(storage)
        self.scratch = scratch
        self.snapshot = snapshot
        self.keys: dict[str, str] = {}
        for cache in reversed(instance.key_files()):
            self.keys.update(load_keys(cache))

    def save(self) -> None:
        mine = load_keys(self.instance.key_cache)
        mine.update(self.keys)
        save_keys(self.instance.key_cache, mine)

    # -- keys -------------------------------------------------------------
    def message_dbs(self) -> list[Path]:
        return sorted(p for p in (self.storage / "message").glob("message_[0-9]*.db"))

    def needed(self) -> list[Path]:
        return [self.storage / "contact/contact.db", self.storage / "session/session.db", *self.message_dbs()]

    def ensure_keys(self, force: bool = False) -> None:
        salts = {db_salt(p) for p in self.needed()}
        missing = salts if force else salts - self.keys.keys()
        if not missing:
            return
        found = scan_keys(self.instance.pid(), missing)
        if not found:
            raise RuntimeError("could not find database keys in WeChat memory; capture them at login: "
                               "`wxkit keys --instance … --trap 300 --click` with WeChat on its login window")
        self.keys.update(found)
        self.save()

    # -- querying ---------------------------------------------------------
    def query(self, db: Path, sql: str) -> list[dict]:
        key = self.keys.get(db_salt(db))
        if not key:
            for cache in self.instance.key_files():
                if key := derive_key(db, cache):
                    self.keys[db_salt(db)] = key
                    break
        if not key:
            raise RuntimeError(f"no key for {db.name}; run ensure_keys()")
        tmp = Path(tempfile.mkdtemp(prefix="wxsnap-", dir=self.scratch)) if self.snapshot else None
        try:
            if tmp:
                os.chmod(tmp, 0o700)
                for suffix in ("", "-wal"):
                    src = Path(str(db) + suffix)
                    if src.exists():
                        shutil.copy2(src, tmp / (db.name + suffix))
            target = str(tmp / db.name) if tmp else db.resolve().as_uri() + "?mode=ro"
            script = f".bail on\nPRAGMA key = \"x'{key}'\";\nPRAGMA query_only=ON;\n.mode json\n{sql.rstrip(';')};\n"
            out = subprocess.run(["sqlcipher", "-batch", "-init", "/dev/null", target], input=script,
                                 capture_output=True, text=True, timeout=120)
        finally:
            if tmp:
                shutil.rmtree(tmp, ignore_errors=True)
        if out.returncode != 0:
            raise RuntimeError(f"sqlcipher failed on {db.name}: {out.stderr.strip()[-300:]}")
        text = out.stdout.strip()
        # `PRAGMA key` prints "ok" before the JSON array
        start = text.find("[")
        return json.loads(text[start:]) if start >= 0 else []

    def contacts(self) -> dict[str, dict]:
        rows = self.query(self.storage / "contact/contact.db",
                          "SELECT username, coalesce(remark,'') AS remark, coalesce(nick_name,'') AS nick, "
                          "coalesce(local_type,0) AS local_type, coalesce(verify_flag,0) AS verify_flag FROM contact")
        return {r["username"]: r for r in rows}

    @staticmethod
    def table_for(username: str) -> str:
        return "Msg_" + hashlib.md5(username.encode()).hexdigest()

    def tables(self, db: Path) -> list[str]:
        rows = self.query(db, "SELECT name FROM sqlite_schema WHERE type='table' AND name LIKE 'Msg_%'")
        return [r["name"] for r in rows]

    def all_salts(self) -> dict[str, Path]:
        return {db_salt(p): p for p in sorted(self.storage.rglob("*.db")) if p.stat().st_size >= 4096}

    def history(self, username: str, owner: str, limit: int = 2000, after: int | None = None) -> list[dict]:
        """Rows of one conversation from every message_N.db (newest `limit`), oldest first.

        Returns plain dicts: local_id, ts, kind, raw text, sender account, outgoing.
        """
        table = self.table_for(username)
        rows: list[dict] = []
        for db in self.message_dbs():
            if table not in self.tables(db):
                continue
            columns = {r["name"] for r in self.query(db, f"SELECT name FROM pragma_table_info('{table}')")}
            content = "message_content" if "message_content" in columns else "content"
            sender_col = "real_sender_id" if "real_sender_id" in columns else "0"
            ids = self.name2id(db)
            where = f"WHERE local_id > {int(after)} " if after is not None else ""
            order = "ASC" if after is not None else "DESC"
            found = self.query(db, (
                f"SELECT local_id, create_time, local_type, {sender_col} AS sender_id, "
                f"typeof({content}) AS ctype, "
                f"CASE WHEN typeof({content})='blob' THEN hex({content}) ELSE {content} END AS content "
                f"FROM {table} {where}ORDER BY create_time {order}, local_id {order} LIMIT {int(limit)}"))
            for r in found:
                kind_id = int(r["local_type"] or 0) & 0xFFFFFFFF
                sender = ids.get(int(r["sender_id"] or 0), "")
                rows.append({"local_id": int(r["local_id"]), "ts": float(r["create_time"] or 0),
                             "kind": MESSAGE_KINDS.get(kind_id, "app"), "type": kind_id,
                             "text": decode_content(r["content"], r["ctype"] == "blob"), "sender": sender,
                             "outgoing": sender == owner})
        rows.sort(key=lambda r: (r["ts"], r["local_id"]))
        return rows[-limit:]

    def name2id(self, db: Path) -> dict[int, str]:
        rows = self.query(db, "SELECT rowid AS rid, user_name FROM Name2Id")
        return {r["rid"]: r["user_name"] for r in rows}
