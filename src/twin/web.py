"""Local web dashboard for watching the agent's messages and decisions.

Runs beside the Hub in the same process (``twin web``) and reads the same SQLite
database through its own connection, so a separately running ``twin wechat`` can
also be observed.  Binds to localhost by default; no authentication.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

from .netguard import refuse
from .config import Config
from .events import Message
from .hub import Hub

log = logging.getLogger(__name__)

CHANNEL_LABELS = {"wechat": "微信", "telegram": "Telegram", "console": "控制台", "web": "沙盒"}


def _json(value: str | None, fallback: dict | None = None) -> dict:
    if not value:
        return fallback or {}
    try:
        parsed = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return fallback or {}
    return parsed if isinstance(parsed, dict) else (fallback or {})


class Dashboard:
    def __init__(self, cfg: Config, hub: Hub, loop: asyncio.AbstractEventLoop,
                 db_path: Path, host: str = "127.0.0.1", port: int = 8765):
        self.cfg, self.hub, self.loop, self.db_path = cfg, hub, loop, db_path
        self.started = time.time()
        self.status: dict[str, str] = {"web": "running"}
        self.server = ThreadingHTTPServer((host, port), _Handler)
        self.server.daemon_threads = True
        self.server.dashboard = self
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       name="twin-web", daemon=True)
        self._running = False

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self):
        self._running = True
        self.thread.start()
        log.info("Twin 观察台已启动: %s", self.url)

    def stop(self):
        try:
            if self._running:
                self.server.shutdown()
                self._running = False
            self.server.server_close()
        except OSError:
            pass

    def set_status(self, channel: str, value: str):
        self.status[channel] = value

    # -- control -----------------------------------------------------------
    def inject(self, text: str, owner: bool) -> str:
        msg_id = uuid4().hex
        message = Message("web", "sandbox", msg_id, "owner" if owner else "peer",
                          "我" if owner else "对方", text, outgoing=owner)
        self.loop.call_soon_threadsafe(self.hub.receive, message)
        return msg_id

    def unmute(self, channel: str, chat: str):
        def clear():
            with self.hub.agent.store.db:
                self.hub.agent.store.db.execute(
                    "DELETE FROM takeover WHERE channel=? AND chat=?", (channel, chat))
        self.loop.call_soon_threadsafe(clear)

    # -- queries -----------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(str(self.db_path), timeout=3)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=3000")
        db.execute("PRAGMA query_only=ON")
        return db

    def state(self, channel: str | None, chat: str | None) -> dict:
        db = self._connect()
        try:
            chats, muted = self._chats(db)
            selected = None
            if channel and chat:
                selected = {"channel": channel, "chat": chat}
            elif chats:
                selected = {"channel": chats[0]["channel"], "chat": chats[0]["chat"]}
            if selected:
                known = {(item["channel"], item["chat"]) for item in chats}
                if (selected["channel"], selected["chat"]) not in known:
                    chats.append({
                        "channel": selected["channel"], "chat": selected["chat"],
                        "title": self._title(selected["channel"], selected["chat"], {}),
                        "last_ts": 0, "last_text": "", "count": 0,
                        "muted_until": 0, "label": CHANNEL_LABELS.get(selected["channel"], selected["channel"]),
                    })
            messages = self._timeline(db, selected) if selected else []
            turns = self._turns(db, selected) if selected else []
            cursors = {}
            cursor_path = self.cfg.data_dir / "wechat-cursors.json"
            if cursor_path.exists():
                cursors = _json(cursor_path.read_text(), {})
            return {
                "now": time.time(),
                "started": self.started,
                "selected": selected,
                "chats": chats,
                "messages": messages,
                "turns": turns,
                "muted_until": muted.get((selected["channel"], selected["chat"]), 0) if selected else 0,
                "dry_run": bool(self.cfg.agent.dry_run),
                "model": getattr(self.hub.agent.llm, "name", "?"),
                "channels": dict(self.status),
                "cursors": cursors,
                "takeover_minutes": self.cfg.agent.takeover_minutes,
            }
        finally:
            db.close()

    def _title(self, channel: str, chat: str, payload: dict) -> str:
        if channel == "web":
            return "沙盒"
        if channel == "console":
            return "控制台"
        return payload.get("chat_title") or chat

    def _chats(self, db: sqlite3.Connection) -> tuple[list[dict], dict]:
        latest: dict[tuple[str, str], dict] = {}
        counts: dict[tuple[str, str], int] = {}
        for row in db.execute("""
            SELECT channel, chat, ts, payload FROM (
                SELECT channel, chat, ts, payload,
                       ROW_NUMBER() OVER (PARTITION BY channel, chat
                                          ORDER BY ts DESC, rowid DESC) AS rn
                FROM messages
            ) WHERE rn = 1
        """):
            payload = _json(row["payload"])
            key = (row["channel"], row["chat"])
            latest[key] = {"last_ts": row["ts"], "last_text": payload.get("text", ""),
                           "last_payload": payload}
        for row in db.execute("SELECT channel, chat, COUNT(*) AS n FROM messages GROUP BY channel, chat"):
            counts[(row["channel"], row["chat"])] = row["n"]
        for row in db.execute("""
            SELECT channel, chat, payload FROM (
                SELECT channel, chat, payload,
                       ROW_NUMBER() OVER (PARTITION BY channel, chat ORDER BY rowid DESC) AS rn
                FROM previews
            ) WHERE rn = 1
        """):
            payload = _json(row["payload"])
            key = (row["channel"], row["chat"])
            ts = float(payload.get("ts") or 0)
            if key not in latest or ts > latest[key]["last_ts"]:
                latest[key] = {"last_ts": ts, "last_text": payload.get("text", ""),
                               "last_payload": payload}
            counts[key] = counts.get(key, 0) + 1
        muted = {(row["channel"], row["chat"]): row["until"]
                 for row in db.execute("SELECT channel, chat, until FROM takeover")}
        chats = []
        for key, data in latest.items():
            payload = data.get("last_payload", {})
            chats.append({
                "channel": key[0], "chat": key[1],
                "title": self._title(key[0], key[1], payload),
                "last_ts": data["last_ts"],
                "last_text": (data["last_text"] or "")[:80],
                "count": counts.get(key, 0),
                "muted_until": muted.get(key, 0),
                "label": CHANNEL_LABELS.get(key[0], key[0]),
            })
        key = ("web", "sandbox")
        if key not in latest:
            chats.append({
                "channel": "web", "chat": "sandbox", "title": "沙盒",
                "last_ts": 0, "last_text": "在这里试一句话，观察它的决策",
                "count": 0, "muted_until": muted.get(key, 0), "label": "沙盒",
            })
        chats.sort(key=lambda item: (item["last_ts"], item["channel"] != "web"), reverse=True)
        return chats, muted

    def _timeline(self, db: sqlite3.Connection, selected: dict) -> list[dict]:
        channel, chat = selected["channel"], selected["chat"]
        rows: list[dict] = []
        for row in db.execute("""
            SELECT ts, payload FROM messages WHERE channel=? AND chat=?
            ORDER BY ts DESC, rowid DESC LIMIT 200
        """, (channel, chat)):
            payload = _json(row["payload"])
            payload["ts"] = row["ts"]
            payload["preview"] = False
            rows.append(payload)
        for row in db.execute("""
            SELECT rowid, payload FROM previews WHERE channel=? AND chat=?
            ORDER BY rowid DESC LIMIT 200
        """, (channel, chat)):
            payload = _json(row["payload"])
            payload.setdefault("ts", 0)
            payload["preview"] = True
            rows.append(payload)
        rows.sort(key=lambda item: (float(item.get("ts") or 0), item.get("preview", False)))
        for payload in rows:
            payload.setdefault("text", "")
            payload.setdefault("sender_name", "")
            payload.setdefault("kind", "text")
            payload.setdefault("msg_id", "")
        return rows[-200:]

    def _turns(self, db: sqlite3.Connection, selected: dict) -> list[dict]:
        rows = []
        for row in db.execute("""
            SELECT ts, focus, action, outcome, preview, strength, tone, cue, turn_id
            FROM turns WHERE channel=? AND chat=? ORDER BY rowid DESC LIMIT 40
        """, (selected["channel"], selected["chat"])):
            rows.append({"ts": row["ts"], "focus": row["focus"], "action": row["action"],
                         "outcome": row["outcome"], "preview": bool(row["preview"]),
                         "strength": row["strength"] or 0, "tone": row["tone"] or "neutral",
                         "cue": row["cue"] or "", "turn_id": row["turn_id"] or ""})
        rows.reverse()
        return rows

    def trace(self, turn_id: str, channel: str | None, chat: str | None) -> dict:
        db = self._connect()
        try:
            if not turn_id and channel and chat:
                row = db.execute(
                    "SELECT turn_id FROM turns WHERE channel=? AND chat=? AND turn_id!='' "
                    "ORDER BY rowid DESC LIMIT 1", (channel, chat)).fetchone()
                turn_id = row["turn_id"] if row else ""
            if not turn_id:
                return {"turn_id": "", "stages": []}
            stages = []
            for row in db.execute("SELECT ts, stage, payload FROM traces WHERE turn_id=? "
                                  "ORDER BY rowid", (turn_id,)):
                stages.append({"ts": row["ts"], "stage": row["stage"],
                               "payload": _json(row["payload"])})
            return {"turn_id": turn_id, "stages": stages}
        finally:
            db.close()


class _Handler(BaseHTTPRequestHandler):
    server: ThreadingHTTPServer

    def _refused(self) -> bool:
        reason = refuse(self.command, self.headers.get("Host"), self.headers.get("Origin"),
                        self.headers.get("Referer"))
        if reason:
            self._json(403, {"error": reason})
        return bool(reason)

    def do_GET(self):
        if self._refused():
            return
        parsed = urlparse(self.path)
        if parsed.path == "/":
            self._send(200, "text/html; charset=utf-8", PAGE.encode())
            return
        if parsed.path == "/api/state":
            query = parse_qs(parsed.query)
            channel = (query.get("channel") or [None])[0]
            chat = (query.get("chat") or [None])[0]
            try:
                payload = self.server.dashboard.state(channel, chat)
            except (sqlite3.Error, OSError) as error:
                self._json(500, {"error": str(error)})
                return
            self._json(200, payload)
            return
        if parsed.path == "/api/trace":
            query = parse_qs(parsed.query)
            turn_id = (query.get("turn_id") or [""])[0]
            channel = (query.get("channel") or [None])[0]
            chat = (query.get("chat") or [None])[0]
            try:
                payload = self.server.dashboard.trace(turn_id, channel, chat)
            except (sqlite3.Error, OSError) as error:
                self._json(500, {"error": str(error)})
                return
            self._json(200, payload)
            return
        if parsed.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        self._send(404, "text/plain; charset=utf-8", b"not found")

    def do_POST(self):
        if self._refused():
            return
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._json(400, {"error": "invalid json"})
            return
        if parsed.path == "/api/inject":
            text = str(body.get("text") or "").strip()
            if not text or len(text) > 2000:
                self._json(400, {"error": "消息需要 1–2000 个字符"})
                return
            msg_id = self.server.dashboard.inject(text, bool(body.get("owner")))
            self._json(200, {"ok": True, "msg_id": msg_id})
            return
        if parsed.path == "/api/unmute":
            channel = str(body.get("channel") or "")
            chat = str(body.get("chat") or "")
            if not channel or not chat:
                self._json(400, {"error": "missing channel/chat"})
                return
            self.server.dashboard.unmute(channel, chat)
            self._json(200, {"ok": True})
            return
        self._json(404, {"error": "not found"})

    def _send(self, code: int, content_type: str, body: bytes):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, payload: dict):
        self._send(code, "application/json; charset=utf-8",
                   json.dumps(payload, ensure_ascii=False).encode())

    def log_message(self, fmt, *args):
        log.debug("web %s " + fmt, self.address_string(), *args)


PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Twin 观察台</title>
<style>
:root {
  --paper: #f2eee5;
  --panel: #fbf9f4;
  --card: #ffffff;
  --ink: #22231f;
  --muted: #77766d;
  --line: #ded8ca;
  --accent: #0f6657;
  --accent-soft: #e3efe9;
  --amber: #a96518;
  --amber-soft: #fbf0dd;
  --rose: #8d3f3f;
  --shadow: 0 1px 2px rgba(40, 36, 28, .06), 0 8px 24px rgba(40, 36, 28, .04);
}
* { box-sizing: border-box; }
html, body { height: 100%; }
body {
  margin: 0; background: var(--paper); color: var(--ink);
  font: 14px/1.55 "Noto Sans CJK SC", "Source Han Sans SC", "PingFang SC",
        "Microsoft YaHei", system-ui, sans-serif;
}
button, textarea, input { font: inherit; }
header {
  display: flex; align-items: center; justify-content: space-between; gap: 18px;
  padding: 14px 22px; background: var(--panel); border-bottom: 1px solid var(--line);
  position: sticky; top: 0; z-index: 5;
}
.brand { display: flex; align-items: center; gap: 12px; min-width: 0; }
.mark {
  width: 34px; height: 34px; border-radius: 9px; background: var(--accent); color: #fff;
  display: grid; place-items: center; font-weight: 700; font-family: ui-monospace, monospace;
}
h1 { font-size: 16px; margin: 0; letter-spacing: .02em; }
header p { margin: 1px 0 0; color: var(--muted); font-size: 12px; }
.status { display: flex; gap: 6px; flex-wrap: wrap; justify-content: flex-end; }
.chip {
  padding: 3px 9px; border: 1px solid var(--line); border-radius: 999px;
  background: #fff; font-size: 11.5px; color: var(--muted); white-space: nowrap;
}
.chip b { color: var(--ink); font-weight: 600; }
.chip.ok { border-color: #b9d8cb; background: var(--accent-soft); color: var(--accent); }
.chip.err { border-color: #e4bdbd; background: #f9eaea; color: var(--rose); }
.chip.preview { border-color: #e5cfa8; background: var(--amber-soft); color: var(--amber); }
main {
  display: grid; grid-template-columns: 264px minmax(0, 1fr) 340px;
  height: calc(100vh - 64px); overflow: hidden;
}
aside, section { min-height: 0; }
.chats, .decisions { background: var(--panel); overflow-y: auto; }
.chats { border-right: 1px solid var(--line); padding: 14px 10px 30px; }
.decisions { border-left: 1px solid var(--line); padding: 14px 14px 40px; }
.timeline { display: flex; flex-direction: column; background: var(--paper); min-width: 0; }
.section-head {
  display: flex; align-items: baseline; justify-content: space-between;
  padding: 4px 6px 10px;
}
.section-head h2 { font-size: 12px; text-transform: uppercase; letter-spacing: .08em; color: var(--muted); margin: 0; }
.section-head span { font-size: 11px; color: var(--muted); }
.chat {
  width: 100%; text-align: left; border: 1px solid transparent; background: transparent;
  padding: 9px 10px; border-radius: 10px; cursor: pointer; margin-bottom: 2px;
}
.chat:hover { background: #f2efe7; }
.chat.active { background: var(--accent-soft); border-color: #c9ded4; }
.chat-top { display: flex; align-items: center; gap: 7px; }
.chat-name { font-weight: 600; font-size: 13px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chat-label {
  font-size: 10.5px; color: var(--accent); background: #e7f1ec; border-radius: 999px;
  padding: 1px 6px; flex: none;
}
.chat-preview { color: var(--muted); font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; margin-top: 2px; }
.chat-meta { display: flex; gap: 8px; color: #99978c; font-size: 10.5px; margin-top: 3px; }
.muted-dot { color: var(--rose); }
.timeline-head {
  display: flex; align-items: flex-start; justify-content: space-between; gap: 12px;
  padding: 14px 20px 10px; border-bottom: 1px solid var(--line); background: rgba(242, 238, 229, .92);
}
.timeline-head h2 { margin: 0; font-size: 15px; }
.timeline-head p { margin: 2px 0 0; color: var(--muted); font-size: 12px; }
.ghost {
  border: 1px solid var(--line); background: #fff; color: var(--ink);
  border-radius: 8px; padding: 5px 10px; cursor: pointer;
}
.ghost:hover { border-color: var(--accent); color: var(--accent); }
.messages { flex: 1; overflow-y: auto; padding: 18px 20px 28px; display: flex; flex-direction: column; gap: 12px; }
.empty { margin: auto; text-align: center; color: var(--muted); max-width: 360px; }
.empty strong { display: block; color: var(--ink); margin-bottom: 4px; }
.msg { display: flex; flex-direction: column; max-width: min(78%, 720px); }
.msg.out { align-self: flex-end; align-items: flex-end; }
.msg.in { align-self: flex-start; align-items: flex-start; }
.msg .meta { display: flex; gap: 6px; align-items: center; color: var(--muted); font-size: 10.5px; margin: 0 3px 3px; }
.bubble {
  padding: 9px 13px; border-radius: 14px; white-space: pre-wrap; word-break: break-word;
  background: var(--card); border: 1px solid var(--line); box-shadow: var(--shadow);
}
.msg.out .bubble { background: var(--accent); border-color: var(--accent); color: #fff; }
.msg.preview .bubble { background: var(--amber-soft); border: 1px dashed #d9b77e; color: var(--ink); }
.tag { border-radius: 999px; padding: 0 6px; font-size: 10px; border: 1px solid var(--line); background: #fff; }
.tag.agent { color: var(--amber); border-color: #e2c99f; background: #fff8ea; }
.tag.preview { color: var(--amber); border-color: #e2c99f; background: #fff8ea; }
.tag.human { color: var(--accent); border-color: #bdd8cd; background: #edf6f1; }
.composer {
  display: grid; grid-template-columns: 1fr auto; gap: 8px; padding: 12px 20px 16px;
  border-top: 1px solid var(--line); background: var(--panel);
}
.composer textarea {
  width: 100%; resize: none; min-height: 42px; max-height: 130px; padding: 9px 11px;
  border: 1px solid var(--line); border-radius: 10px; background: #fff; color: var(--ink);
}
.composer textarea:focus { outline: 2px solid #bcd9cd; border-color: var(--accent); }
.composer-side { display: flex; flex-direction: column; justify-content: space-between; align-items: stretch; gap: 6px; }
.composer label { color: var(--muted); font-size: 11px; display: flex; align-items: center; gap: 5px; white-space: nowrap; }
.primary {
  border: 0; background: var(--accent); color: #fff; border-radius: 9px;
  padding: 8px 16px; cursor: pointer; font-weight: 600;
}
.primary:disabled { opacity: .45; cursor: default; }
.hint { color: var(--muted); font-size: 11px; padding: 0 20px 10px; background: var(--panel); }
.turn {
  border: 1px solid var(--line); border-left: 3px solid var(--accent);
  background: var(--card); border-radius: 9px; padding: 8px 10px; margin-bottom: 7px;
}
.turn.listen { border-left-color: #b9b4a4; }
.turn.wait { border-left-color: var(--amber); }
.turn.research { border-left-color: #5a6fa8; }
.turn-top { display: flex; align-items: center; gap: 7px; }
.badge {
  font-family: ui-monospace, monospace; font-size: 10.5px; padding: 0 6px;
  border-radius: 5px; background: var(--accent-soft); color: var(--accent);
}
.turn.listen .badge { background: #f0eee7; color: #6d6a5d; }
.turn.wait .badge { background: var(--amber-soft); color: var(--amber); }
.strength { letter-spacing: 1px; color: var(--accent); font-size: 10px; }
.time { margin-left: auto; color: #a4a193; font-size: 10px; }
.cue { font-size: 12.5px; margin-top: 3px; }
.turn-meta { color: var(--muted); font-size: 10.5px; margin-top: 2px; overflow-wrap: anywhere; }
.kv { display: flex; justify-content: space-between; gap: 10px; padding: 5px 2px; border-bottom: 1px dashed #e8e3d7; font-size: 12px; }
.kv span { color: var(--muted); }
.kv b { font-weight: 500; text-align: right; overflow-wrap: anywhere; }
.banner { display: none; margin: 8px 20px 0; padding: 8px 10px; border-radius: 8px; background: #f9eaea; color: var(--rose); font-size: 12px; }
.banner.show { display: block; }
.trace-link {
  border: 1px solid var(--line); background: #fff; color: var(--accent);
  border-radius: 6px; padding: 1px 7px; font-size: 10px; cursor: pointer;
}
.trace-link:hover { border-color: var(--accent); background: var(--accent-soft); }
.modal {
  position: fixed; inset: 0; z-index: 30; display: none; align-items: center;
  justify-content: center; padding: 22px; background: rgba(30, 28, 22, .48);
}
.modal.show { display: flex; }
.modal-panel {
  width: min(940px, 100%); max-height: 88vh; display: flex; flex-direction: column;
  background: var(--panel); border-radius: 14px; overflow: hidden; box-shadow: 0 24px 70px rgba(28, 24, 16, .3);
}
.modal-head {
  display: flex; align-items: flex-start; justify-content: space-between; gap: 14px;
  padding: 14px 18px; border-bottom: 1px solid var(--line); background: #fff;
}
.modal-head h3 { margin: 0; font-size: 15px; }
.modal-head p { margin: 2px 0 0; color: var(--muted); font-size: 11.5px; }
.modal-body { overflow-y: auto; padding: 14px 18px 26px; }
.stage {
  border: 1px solid var(--line); border-left: 3px solid #cfd8d1; background: var(--card);
  border-radius: 9px; padding: 9px 11px; margin-bottom: 9px;
}
.stage:has(.stage-title) { border-left-color: var(--accent); }
.stage-head { display: flex; align-items: baseline; gap: 8px; }
.stage-title { font-weight: 600; font-size: 12.5px; }
.stage-time { color: var(--muted); font-size: 10.5px; margin-left: auto; }
.stage p { margin: 3px 0 0; color: var(--muted); font-size: 11.5px; }
.stage details { margin-top: 7px; }
.stage summary { cursor: pointer; color: var(--accent); font-size: 12px; }
.stage pre {
  margin: 6px 0 0; padding: 9px 10px; background: #f6f3eb; border: 1px solid #e8e2d5;
  border-radius: 7px; font: 11.5px/1.5 ui-monospace, "SFMono-Regular", Consolas, monospace;
  white-space: pre-wrap; word-break: break-word; max-height: 42vh; overflow: auto;
}
@media (max-width: 1100px) {
  main { grid-template-columns: 220px minmax(0, 1fr); height: auto; }
  .decisions { grid-column: 1 / -1; border-left: 0; border-top: 1px solid var(--line); max-height: 45vh; }
  .timeline { min-height: 70vh; }
}
@media (max-width: 720px) {
  header { align-items: flex-start; flex-direction: column; }
  main { display: flex; flex-direction: column; height: auto; }
  .chats { display: flex; gap: 6px; overflow-x: auto; border-right: 0; border-bottom: 1px solid var(--line); padding: 8px; }
  .chat { min-width: 190px; }
  .section-head { display: none; }
  .timeline { min-height: 72vh; }
  .msg { max-width: 90%; }
}
</style>
</head>
<body>
<header>
  <div class="brand">
    <div class="mark">T</div>
    <div>
      <h1>Twin 观察台</h1>
      <p id="subtitle">正在连接…</p>
    </div>
  </div>
  <div class="status" id="status"></div>
</header>
<main>
  <aside class="chats">
    <div class="section-head"><h2>会话</h2><span id="chat-count"></span></div>
    <div id="chat-list"></div>
  </aside>
  <section class="timeline">
    <div class="timeline-head">
      <div>
        <h2 id="chat-title">—</h2>
        <p id="chat-meta"></p>
      </div>
      <div style="display:flex;gap:6px">
        <button class="ghost" id="trace-latest">最新决策链</button>
        <button class="ghost" id="refresh">刷新</button>
      </div>
    </div>
    <div class="banner" id="banner"></div>
    <div class="messages" id="messages" aria-live="polite"></div>
    <form class="composer" id="composer">
      <textarea id="text" rows="2" placeholder="在沙盒里说一句，观察它的动作和回复；不会发到微信"></textarea>
      <div class="composer-side">
        <label><input type="checkbox" id="owner"> 以本人身份</label>
        <button class="primary" id="send" type="submit">发送到沙盒</button>
      </div>
    </form>
    <div class="hint">沙盒消息只进入本进程；微信里的真实收发会通过共享数据库出现在左侧。</div>
  </section>
  <aside class="decisions">
    <div class="section-head"><h2>决策</h2><span id="turn-count"></span></div>
    <div id="turns"></div>
    <div class="section-head" style="margin-top:14px"><h2>运行状态</h2></div>
    <div id="runtime"></div>
  </aside>
</main>
<div class="modal" id="modal" aria-hidden="true">
  <div class="modal-panel" role="dialog" aria-modal="true" aria-labelledby="modal-title">
    <div class="modal-head">
      <div>
        <h3 id="modal-title">决策链</h3>
        <p id="modal-meta">完整输入、候选、校验、表达和发送</p>
      </div>
      <button class="ghost" id="modal-close">关闭</button>
    </div>
    <div class="modal-body" id="modal-body"></div>
  </div>
</div>
<script>
const $ = id => document.getElementById(id);
let selected = null;
try { selected = JSON.parse(localStorage.getItem('twin.selected') || 'null'); } catch (e) {}
let lastMessages = [];
let loadedOnce = false;
let lastTurnId = '';

const labels = {wechat: '微信', telegram: 'Telegram', console: '控制台', web: '沙盒'};
const esc = value => String(value ?? '').replace(/[&<>"']/g,
  c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));

function fmt(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  return d.toLocaleTimeString('zh-CN', {hour12: false});
}
function fmtDate(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  return d.toLocaleString('zh-CN', {month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit'});
}
function strength(n) {
  n = Math.max(0, Math.min(5, Number(n) || 0));
  return '●'.repeat(n) + '○'.repeat(5 - n);
}
function nearBottom(el) {
  return el.scrollHeight - el.scrollTop - el.clientHeight < 90;
}

async function refresh() {
  const q = selected ? `?channel=${encodeURIComponent(selected.channel)}&chat=${encodeURIComponent(selected.chat)}` : '';
  try {
    const response = await fetch('/api/state' + q);
    const data = await response.json();
    if (data.error) {
      $('banner').textContent = '读取失败：' + data.error;
      $('banner').classList.add('show');
      return;
    }
    $('banner').classList.remove('show');
    if (data.selected) {
      selected = data.selected;
      localStorage.setItem('twin.selected', JSON.stringify(selected));
    }
    render(data);
    loadedOnce = true;
  } catch (error) {
    $('banner').textContent = '无法连接观察台：' + error;
    $('banner').classList.add('show');
  }
}

function render(data) {
  $('subtitle').textContent = `${data.model} · ${data.dry_run ? '预览模式（不会发送）' : '真实发送'}`;
  $('status').innerHTML = Object.entries(data.channels).map(([name, value]) => {
    const ok = /running|starting|ok/i.test(value);
    const cls = ok ? 'ok' : 'err';
    return `<span class="chip ${cls}"><b>${esc(labels[name] || name)}</b> ${esc(value)}</span>`;
  }).join('') + `<span class="chip ${data.dry_run ? 'preview' : ''}">dry_run <b>${data.dry_run}</b></span>`;

  $('chat-count').textContent = `${data.chats.length}`;
  $('chat-list').innerHTML = data.chats.map(item => {
    const active = selected && item.channel === selected.channel && item.chat === selected.chat;
    const muted = item.muted_until > data.now;
    return `<button class="chat ${active ? 'active' : ''}" data-channel="${esc(item.channel)}" data-chat="${esc(item.chat)}">
      <div class="chat-top"><span class="chat-name">${esc(item.title || item.chat)}</span>
        <span class="chat-label">${esc(item.label)}</span></div>
      <div class="chat-preview">${esc(item.last_text || '暂无消息')}</div>
      <div class="chat-meta"><span>${item.count} 条</span><span>${fmtDate(item.last_ts)}</span>
        ${muted ? '<span class="muted-dot">接管中</span>' : ''}</div>
    </button>`;
  }).join('');
  document.querySelectorAll('.chat').forEach(button => {
    button.onclick = () => {
      selected = {channel: button.dataset.channel, chat: button.dataset.chat};
      localStorage.setItem('twin.selected', JSON.stringify(selected));
      refresh();
    };
  });

  $('chat-title').textContent = selected ? (data.chats.find(c => c.channel === selected.channel && c.chat === selected.chat)?.title || selected.chat) : '—';
  const muteText = data.muted_until > data.now
    ? ` · 接管至 ${fmtDate(data.muted_until)}` : '';
  $('chat-meta').textContent = selected
    ? `${labels[selected.channel] || selected.channel} / ${selected.chat}${muteText}` : '';

  const box = $('messages');
  const stick = nearBottom(box) || !loadedOnce;
  $('messages').innerHTML = data.messages.length ? data.messages.map(m => {
    const out = !!m.outgoing;
    const tags = [];
    if (m.by_agent) tags.push('<span class="tag agent">agent</span>');
    else if (out) tags.push('<span class="tag human">本人</span>');
    if (m.preview) tags.push('<span class="tag preview">预览</span>');
    const text = m.text || (m.kind && m.kind !== 'text' ? `[${esc(m.kind)}]` : '');
    return `<div class="msg ${out ? 'out' : 'in'} ${m.preview ? 'preview' : ''}">
      <div class="meta"><span>${esc(m.sender_name || (out ? '我' : ''))}</span>
        <span>${fmt(m.ts)}</span>${tags.join('')}
        <span title="${esc(m.msg_id)}">#${esc(String(m.msg_id || '').slice(0, 6))}</span></div>
      <div class="bubble">${esc(text)}</div>
    </div>`;
  }).join('') : `<div class="empty"><strong>还没有消息</strong>
      ${selected && selected.channel === 'web' ? '在下方输入一句话，观察它是否回复、等待或保持沉默。' : '收到新消息后会自动出现在这里。'}
    </div>`;
  if (stick) box.scrollTop = box.scrollHeight;

  $('turn-count').textContent = `${data.turns.length}`;
  lastTurnId = data.turns.length ? data.turns[data.turns.length - 1].turn_id : '';
  $('turns').innerHTML = data.turns.length ? data.turns.map(turn => {
    const link = turn.turn_id
      ? `<button class="trace-link" data-turn="${esc(turn.turn_id)}">决策链</button>` : '';
    return `<div class="turn ${esc(turn.action)}">
      <div class="turn-top"><span class="badge">${esc(turn.action)}</span>
        <span class="strength" title="意愿 ${turn.strength}/5">${strength(turn.strength)}</span>
        <span class="time">${fmt(turn.ts)}</span>${link}</div>
      <div class="cue">${esc(turn.cue || '—')}</div>
      <div class="turn-meta">focus ${esc(turn.focus)} · ${esc(turn.outcome)} · ${esc(turn.tone)}
        ${turn.preview ? ' · 预览' : ''}</div>
    </div>`;
  }).join('') : '<div class="empty" style="margin:8px">还没有决策记录。</div>';
  document.querySelectorAll('.trace-link').forEach(button => {
    button.onclick = event => {
      event.stopPropagation();
      openTrace(button.dataset.turn);
    };
  });

  const muted = data.muted_until > data.now;
  $('runtime').innerHTML = `
    <div class="kv"><span>模式</span><b>${data.dry_run ? '预览' : '真实发送'}</b></div>
    <div class="kv"><span>接管截止</span><b>${muted ? fmtDate(data.muted_until) : '未接管'}</b></div>
    <div class="kv"><span>接管时长</span><b>${data.takeover_minutes} 分钟</b></div>
    <div class="kv"><span>微信游标</span><b>${Object.entries(data.cursors).map(([c, v]) => `${esc(c)}=${esc(v)}`).join('<br>') || '—'}</b></div>
    <div class="kv"><span>运行时长</span><b>${Math.max(0, Math.round((data.now - data.started) / 60))} 分钟</b></div>
    ${muted && selected ? `<button class="ghost" id="unmute" style="margin-top:10px;width:100%">解除本会话接管</button>` : ''}`;
  const unmute = $('unmute');
  if (unmute) unmute.onclick = async () => {
    await fetch('/api/unmute', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(selected)});
    refresh();
  };
}

const stageNames = {
  turn_start: '触发', scene: '观察到的场景', rhythm: '节奏等待',
  decide_shortcut: '规则短路', decide_request: '决策输入',
  decide_response: '决策模型原始输出', decide_parsed: '候选、校验与选择',
  decide_error: '决策解析错误', wait: '复判等待',
  express_request: '表达输入', express_response: '表达模型原始输出',
  express_bubbles: '筛选后的气泡', express_skipped: '表达跳过',
  tool: '工具调用', tool_result: '工具结果',
  delivery: '发送', delivery_skipped: '发送跳过',
  turn_end: '本轮结束', error: '错误'
};

function stageSummary(item) {
  const p = item.payload || {};
  switch (item.stage) {
    case 'turn_start': return `${(p.batch || []).length} 条新消息 · ${p.preview ? '预览' : '真实发送'}`;
    case 'scene': return `本人样本 ${p.owner_samples || 0} 条 · 历史 ${(p.data && p.data.history || []).length} 条 · 示例 ${(p.data && p.data.examples || []).length} 条`;
    case 'rhythm': return `本次延迟 ${p.latency_due}s`;
    case 'decide_request': return `${p.model || ''} · followup=${p.followup}`;
    case 'decide_response': return `输出 ${(p.raw || '').length} 字符${p.reasoning ? ' · 含 reasoning' : ' · 无 reasoning'}`;
    case 'decide_parsed': return p.chosen ? `选择 ${p.chosen.action} · 意愿 ${p.chosen.strength}${p.fallback ? ' · 回退：' + p.fallback : ''}` : `无有效候选${p.fallback ? ' · ' + p.fallback : ''}`;
    case 'wait': return `等待 ${p.seconds}s 后复判`;
    case 'express_request': return `动作 ${(p.prompt && p.prompt.action) || ''}`;
    case 'express_response': return `输出 ${(p.raw || '').length} 字符${p.reasoning ? ' · 含 reasoning' : ''}`;
    case 'express_bubbles': return `保留 ${(p.lines || []).length} 条，上限 ${p.limit}`;
    case 'delivery': return `第 ${(p.index || 0) + 1} 条 · ${p.outcome}`;
    case 'delivery_skipped': return `跳过：${p.reason}`;
    case 'turn_end': return `结束：${p.status}`;
    case 'error': return `${p.type}: ${p.message}`;
    default: return '';
  }
}

function block(title, value, open = false) {
  const text = typeof value === 'string' ? value : JSON.stringify(value, null, 2);
  return `<details ${open ? 'open' : ''}><summary>${esc(title)}</summary><pre>${esc(text)}</pre></details>`;
}

function renderStage(item) {
  const p = item.payload || {};
  let body = '';
  if (p.system) body += block('system prompt', p.system);
  if (p.prompt) body += block('user prompt', p.prompt, true);
  if (p.raw) body += block('模型原始输出', p.raw, true);
  if (p.reasoning) body += block('模型 reasoning', p.reasoning, true);
  if (Array.isArray(p.lines)) body += block(`最终气泡（${p.lines.length}）`, p.lines.join('\n') || '（无）', true);
  if (p.data) body += block('完整场景 JSON', p.data);
  if (p.chosen !== undefined) body += block('最终选择', p.chosen, true);
  if (p.valid) body += block('通过校验的候选', p.valid);
  if (p.ignored && p.ignored.length) body += block('被丢弃的候选', p.ignored);
  if (p.batch) body += block('触发消息', p.batch);
  if (p.decision) body += block('规则决定', p.decision, true);
  if (p.tool_result) body += block('工具结果', p.tool_result);
  if (p.name) body += block('工具', p.name, true);
  if (p.text) body += block('文本', p.text, true);
  if (p.error) body += block('错误', p.error, true);
  if (!body) body = block('原始数据', p);
  return `<div class="stage"><div class="stage-head">
      <span class="stage-title">${esc(stageNames[item.stage] || item.stage)}</span>
      <span class="stage-time">${fmt(item.ts)}</span></div>
    <p>${esc(stageSummary(item))}</p>${body}</div>`;
}

function renderTrace(data) {
  const stages = data.stages || [];
  $('modal-meta').textContent = stages.length
    ? `turn ${String(data.turn_id || '').slice(0, 12)} · ${stages.length} 个阶段 · ${fmt(stages[0].ts)} → ${fmt(stages[stages.length - 1].ts)}`
    : `turn ${data.turn_id || '—'}`;
  $('modal-body').innerHTML = stages.length
    ? stages.map(renderStage).join('')
    : '<div class="empty"><strong>这一轮没有决策链记录</strong>旧数据或该通道没有启用追踪。</div>';
}

async function openTrace(turnId) {
  $('modal').classList.add('show');
  $('modal').setAttribute('aria-hidden', 'false');
  $('modal-title').textContent = '决策链';
  $('modal-meta').textContent = '读取中…';
  $('modal-body').innerHTML = '<div class="empty">读取中…</div>';
  const query = turnId
    ? `turn_id=${encodeURIComponent(turnId)}`
    : `channel=${encodeURIComponent(selected ? selected.channel : '')}&chat=${encodeURIComponent(selected ? selected.chat : '')}`;
  try {
    const response = await fetch('/api/trace?' + query);
    const data = await response.json();
    if (data.error) throw new Error(data.error);
    renderTrace(data);
  } catch (error) {
    $('modal-body').innerHTML = `<div class="banner show">${esc(error)}</div>`;
  }
}

function closeModal() {
  $('modal').classList.remove('show');
  $('modal').setAttribute('aria-hidden', 'true');
}
$('modal-close').onclick = closeModal;
$('modal').addEventListener('click', event => { if (event.target === $('modal')) closeModal(); });
document.addEventListener('keydown', event => { if (event.key === 'Escape') closeModal(); });
$('trace-latest').onclick = () => {
  if (lastTurnId) openTrace(lastTurnId);
  else if (selected) openTrace('');
  else { $('modal').classList.add('show'); renderTrace({turn_id: '', stages: []}); }
};

$('refresh').onclick = refresh;
$('composer').onsubmit = async event => {
  event.preventDefault();
  const text = $('text').value.trim();
  if (!text) return;
  $('send').disabled = true;
  try {
    const response = await fetch('/api/inject', {method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({text, owner: $('owner').checked})});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || '发送失败');
    $('text').value = '';
    selected = {channel: 'web', chat: 'sandbox'};
    localStorage.setItem('twin.selected', JSON.stringify(selected));
    setTimeout(refresh, 200);
  } catch (error) {
    $('banner').textContent = String(error);
    $('banner').classList.add('show');
  } finally {
    $('send').disabled = false;
  }
};
$('text').addEventListener('keydown', event => {
  if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
    event.preventDefault();
    $('composer').requestSubmit();
  }
});
setInterval(() => { if (!document.hidden) refresh(); }, 1200);
refresh();
</script>
</body>
</html>
"""
