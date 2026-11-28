"""The seam between Twin and an outside brain (MaiBot).

With ``[brain] engine = "maibot"`` Twin stops deciding and writing replies for the
chats it routes there.  It still owns the WeChat channel, the message store, image
descriptions, the takeover / approval rules and the UI.  The brain sees every message
through ``GET /api/brain/events`` (SSE) and talks back through ``POST /api/brain/send``,
where Twin applies the same rules its own agent obeys:

* approval mode → the reply becomes a draft in the console instead of being sent;
* the owner is typing / took the chat over → refused;
* newer messages arrived after what the brain had seen → refused as ``stale`` with
  those messages, so the brain re-plans instead of answering an outdated moment.

Everything that crosses the seam also lands in a timeline (``/api/brain/timeline``),
together with the brain's own monitor events, so the console can show the main loop.
"""

from __future__ import annotations

import asyncio
import collections
import dataclasses
import json
import logging
import secrets
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from .events import Message

if TYPE_CHECKING:
    from .hub import Hub

log = logging.getLogger(__name__)
Chat = tuple[str, str]


class Stale(Exception):
    def __init__(self, newer: list[Message]):
        super().__init__(f"{len(newer)} newer message(s)")
        self.newer = newer


class Blocked(Exception):
    pass


class Brain:
    TIMELINE = 3000

    def __init__(self, hub: "Hub"):
        self.hub = hub
        self.cfg = hub.agent.cfg
        self.store = hub.agent.store
        self.seq = 0
        self.timeline: collections.deque[dict] = collections.deque(maxlen=self.TIMELINE)
        self.subscribers: set[asyncio.Queue] = set()
        self.sent_ids: collections.OrderedDict[tuple[str, str, str], float] = collections.OrderedDict()
        self.token = self._token()

    # -- routing -------------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return self.cfg.brain.engine == "maibot"

    def routes(self, key: Chat) -> bool:
        if not self.enabled:
            return False
        chats = self.cfg.brain.chats
        return not chats or f"{key[0]}:{key[1]}" in chats or key[1] in chats

    def _token(self) -> str:
        """Shared secret for the brain's adapter; the bridge only listens on loopback anyway."""
        path: Path = self.cfg.data_dir / "brain-token"
        try:
            token = path.read_text().strip()
            if token:
                return token
        except OSError:
            pass
        token = secrets.token_urlsafe(24)
        path.write_text(token)
        path.chmod(0o600)
        return token

    def self_id(self, channel_name: str) -> str:
        """The account id this channel speaks as (the brain needs it to tell its own lines apart)."""
        channel = self.hub.channels.get(channel_name)
        native = getattr(channel, "native", None)
        return str(getattr(native, "owner", "") or getattr(channel, "self_id", "") or "")

    # -- events ----------------------------------------------------------------
    def record(self, kind: str, payload: dict[str, Any], *, source: str = "twin") -> dict:
        self.seq += 1
        event = {"seq": self.seq, "ts": time.time(), "type": kind, "source": source, "payload": payload}
        self.timeline.append(event)
        for queue in list(self.subscribers):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                self.subscribers.discard(queue)
        return event

    def message_payload(self, m: Message) -> dict[str, Any]:
        data = dataclasses.asdict(m)
        data["rendered"] = m.render(2400)
        data["self"] = m.outgoing
        data["owner_wrote"] = m.outgoing and not m.by_agent
        if m.media:
            path = Path(m.media)
            if path.parent == self.cfg.data_dir / "media" and path.is_file():
                data["media_url"] = f"/api/media/{path.name}"
        data.pop("media", None)
        return data

    def publish(self, message: Message):
        """A stored message in a routed chat (incoming, the owner's own, or the agent's echo)."""
        ident = (message.channel, message.chat_id, message.msg_id)
        if message.by_agent and ident in self.sent_ids:
            return  # the brain already knows what it sent
        self.record("message", self.message_payload(message))

    def media_updated(self, key: Chat, msg_id: str):
        """A picture finished downloading (and got described) after the message was published."""
        if not self.routes(key):
            return
        row = self.store.db.execute("SELECT payload FROM messages WHERE channel=? AND chat=? AND id=?",
                                    (*key, msg_id)).fetchone()
        if row:
            self.record("message_update", self.message_payload(Message(**json.loads(row[0]))))

    def replay(self, since_seq: int = 0, since_ts: float = 0.0) -> list[dict]:
        events = [e for e in self.timeline if e["seq"] > since_seq]
        if since_ts and (not self.timeline or self.timeline[0]["ts"] > since_ts):
            # The timeline is in memory only: after a restart, rebuild messages from the store.
            rows = self.store.db.execute(
                "SELECT payload FROM messages WHERE ts > ? ORDER BY ts LIMIT 2000", (since_ts,))
            older = []
            for (payload,) in rows:
                m = Message(**json.loads(payload))
                if self.routes(m.key):
                    older.append({"seq": 0, "ts": m.ts, "type": "message", "source": "twin",
                                  "payload": self.message_payload(m)})
            known = {(e["payload"].get("channel"), e["payload"].get("chat_id"), e["payload"].get("msg_id"))
                     for e in events if e["type"] == "message"}
            events = [e for e in older if (e["payload"]["channel"], e["payload"]["chat_id"],
                                           e["payload"]["msg_id"]) not in known] + events
        return events

    # -- sending -----------------------------------------------------------------
    def newer_than(self, key: Chat, seen: str | float | None) -> list[Message]:
        """Messages from other people that arrived after the one the brain answered from."""
        if seen in (None, ""):
            return []
        recent = self.store.recent(key, 60)
        match = None if isinstance(seen, (int, float)) else next((m for m in recent if m.msg_id == str(seen)), None)
        if match is not None:
            cutoff = match.ts
        else:
            try:
                cutoff = float(seen)   # a timestamp
            except (TypeError, ValueError):
                return []
        return [m for m in recent if m.ts > cutoff and not m.outgoing and m.kind != "system"]

    def check(self, key: Chat, seen: str | float | None, force: bool = False):
        channel = self.hub.channels.get(key[0])
        if channel is None or not channel.allows(key[1]):
            raise Blocked("这个会话不在允许范围内")
        if self.store.muted(key):
            raise Blocked("主人接管中")
        if self.store.owner_paused_until(key) > time.time():
            raise Blocked("主人刚在这个会话里说过话")
        if not force and self.cfg.brain.stale_recheck and (newer := self.newer_than(key, seen)):
            raise Stale(newer)

    async def send(self, key: Chat, *, text: str = "", image: str = "", reply_to: str = "",
                   seen: str | float | None = None, force: bool = False, meta: dict | None = None) -> dict:
        try:
            self.check(key, seen, force)
        except Stale as stale:
            self.record("send_stale", {"chat": list(key), "text": text, "newer": [m.msg_id for m in stale.newer]})
            raise
        except Blocked as blocked:
            self.record("send_blocked", {"chat": list(key), "text": text, "reason": str(blocked)})
            raise
        target = self._reply_target(key, reply_to)
        preview = self.hub.is_preview(*key)
        if image:
            path = Path(image)
            if not path.is_file():
                raise Blocked("图片不存在")
            await self.hub.deliver_image(target, str(path), caption=text)
        else:
            if not text.strip():
                raise Blocked("没有要发的内容")
            await self.hub.deliver(target, text)
        latest = None if preview else next(
            (m for m in reversed(self.store.recent(key, 5)) if m.outgoing and m.by_agent), None)
        if latest is not None:
            self.sent_ids[(latest.channel, latest.chat_id, latest.msg_id)] = time.time()
            while len(self.sent_ids) > 500:
                self.sent_ids.popitem(last=False)
        status = "preview" if preview else "sent"
        self.record("send", {"chat": list(key), "status": status, "text": text, "image": bool(image),
                             "reply_to": reply_to, "msg_id": latest.msg_id if latest else "", **(meta or {})})
        return {"status": status, "msg_id": latest.msg_id if latest else "", "ts": latest.ts if latest else time.time()}

    def _reply_target(self, key: Chat, reply_to: str) -> Message:
        if reply_to:
            row = self.store.db.execute("SELECT payload FROM messages WHERE channel=? AND chat=? AND id=?",
                                        (*key, reply_to)).fetchone()
            if row:
                return Message(**json.loads(row[0]))
        return self.hub._target(key)

    # -- reading -------------------------------------------------------------------
    def history(self, key: Chat, *, query: str = "", before: float = 0.0, limit: int = 30,
                around: str = "") -> list[dict]:
        limit = max(1, min(int(limit), 200))
        sql, params = "SELECT payload FROM messages WHERE channel=? AND chat=?", list(key)
        if around:
            row = self.store.db.execute("SELECT ts FROM messages WHERE channel=? AND chat=? AND id=?",
                                        (*key, around)).fetchone()
            if row:
                half = limit // 2
                before_rows = self.store.db.execute(
                    sql + " AND ts <= ? ORDER BY ts DESC LIMIT ?", (*params, row[0], half + 1)).fetchall()
                after_rows = self.store.db.execute(
                    sql + " AND ts > ? ORDER BY ts LIMIT ?", (*params, row[0], half)).fetchall()
                rows = list(reversed(before_rows)) + after_rows
                return [self.message_payload(Message(**json.loads(p))) for (p,) in rows]
        if before:
            sql += " AND ts < ?"
            params.append(before)
        if query:
            for word in query.split()[:4]:
                sql += " AND payload LIKE ?"
                params.append(f"%{word}%")
        rows = self.store.db.execute(sql + " ORDER BY ts DESC LIMIT ?", (*params, limit)).fetchall()
        return [self.message_payload(Message(**json.loads(p))) for (p,) in reversed(rows)]


def mount(app, brain: Brain):
    """Register /api/brain/* on the bridge's FastAPI app."""
    def authorize(request: Request):
        given = request.headers.get("x-twin-brain-token") or request.query_params.get("token", "")
        if not secrets.compare_digest(given, brain.token):
            raise HTTPException(status_code=401, detail="bad brain token")

    def chat_key(body: dict) -> Chat:
        channel, chat = str(body.get("channel") or "wechat"), str(body.get("chat") or "")
        if not chat:
            raise HTTPException(status_code=400, detail="chat is required")
        return channel, chat

    @app.get("/api/brain/status")
    async def status(request: Request):
        authorize(request)
        return {"enabled": brain.enabled, "chats": brain.cfg.brain.chats, "seq": brain.seq,
                "owner_name": brain.cfg.agent.owner_name,
                "channels": {name: brain.self_id(name) for name in brain.hub.channels}}

    @app.get("/api/brain/events")
    async def events(request: Request, since: int = 0, since_ts: float = 0.0):
        authorize(request)
        queue: asyncio.Queue = asyncio.Queue(maxsize=5000)
        backlog = brain.replay(since, since_ts)
        brain.subscribers.add(queue)

        async def stream():
            try:
                for event in backlog:
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        event = await asyncio.wait_for(queue.get(), 15)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            finally:
                brain.subscribers.discard(queue)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/brain/send")
    async def send(request: Request):
        authorize(request)
        body = await request.json()
        key = chat_key(body)
        try:
            return await brain.send(key, text=str(body.get("text") or ""), image=str(body.get("image") or ""),
                                    reply_to=str(body.get("reply_to") or ""), seen=body.get("seen"),
                                    force=bool(body.get("force")), meta=body.get("meta") or None)
        except Stale as stale:
            return JSONResponse(status_code=409, content={
                "status": "stale", "newer": [brain.message_payload(m) for m in stale.newer]})
        except Blocked as blocked:
            return JSONResponse(status_code=423, content={"status": "blocked", "reason": str(blocked)})

    @app.get("/api/brain/history")
    async def history(request: Request, chat: str, channel: str = "wechat", q: str = "", before: float = 0.0,
                      limit: int = 30, around: str = ""):
        authorize(request)
        return {"messages": brain.history((channel, chat), query=q, before=before, limit=limit, around=around)}

    @app.post("/api/brain/monitor")
    async def monitor(request: Request):
        """The brain's own events (planner steps, tool calls, waits) for the shared timeline."""
        authorize(request)
        body = await request.json()
        items = body if isinstance(body, list) else [body]
        for item in items[:200]:
            brain.record(str(item.get("type") or "brain"), item.get("payload") or {}, source="brain")
        return {"ok": True, "seq": brain.seq}

    # -- tools the brain can call (they run here, in Twin's sandboxes) ------------
    async def tool_body(request: Request) -> dict:
        authorize(request)
        return await request.json()

    def tool_event(name: str, args: dict, result: Any = None, error: str = ""):
        brain.record("tool", {"tool": name, "args": args, "result": result, "error": error}, source="twin")

    @app.post("/api/tools/python")
    async def tool_python(request: Request):
        from .tools import python
        body = await tool_body(request)
        try:
            out = await python.evaluate(str(body.get("code") or ""))
            tool_event("python", {"code": body.get("code")}, out[:2000])
            return {"ok": True, "output": out}
        except ValueError as error:
            tool_event("python", {"code": body.get("code")}, error=str(error)[:2000])
            return {"ok": False, "error": str(error)}

    @app.post("/api/tools/python/install")
    async def tool_python_install(request: Request):
        from .tools import python
        body = await tool_body(request)
        packages = body.get("packages") or []
        packages = packages.split() if isinstance(packages, str) else [str(p) for p in packages]
        try:
            out = await python.install(packages)
            tool_event("python_install", {"packages": packages}, out)
            return {"ok": True, "output": out}
        except ValueError as error:
            tool_event("python_install", {"packages": packages}, error=str(error))
            return {"ok": False, "error": str(error)}

    @app.post("/api/tools/python/reset")
    async def tool_python_reset(request: Request):
        from .tools import python
        await tool_body(request)
        out = await python.reset()
        tool_event("python_reset", {}, out)
        return {"ok": True, "output": out}

    @app.post("/api/tools/browse")
    async def tool_browse(request: Request):
        """Look something up with Twin's browser container (bing + page reading)."""
        from .tools.runner import explore
        body = await tool_body(request)
        topic = str(body.get("query") or "").strip()
        if not topic:
            return {"ok": False, "error": "query is required"}
        try:
            finding = await asyncio.wait_for(
                explore(brain.hub.agent.llm, brain.cfg.exploration, topic, initial_url=str(body.get("url") or "")),
                240)
        except Exception as error:   # browser down, model timeout...
            tool_event("browse", {"query": topic}, error=f"{type(error).__name__}: {error}"[:500])
            return {"ok": False, "error": f"{type(error).__name__}: {error}"[:500]}
        result = dataclasses.asdict(finding) if finding else None
        tool_event("browse", {"query": topic}, result)
        return {"ok": bool(finding), "finding": result, "error": "" if finding else "没找到可靠的原文"}

    @app.post("/api/tools/draw")
    async def tool_draw(request: Request):
        """Draw a meme picture and send it to the chat (same quota as Twin's own drawing)."""
        from .tools import draw
        body = await tool_body(request)
        key = chat_key(body)
        concept = str(body.get("concept") or "").strip()[:180]
        if not concept:
            return {"ok": False, "error": "concept is required"}
        job = draw.reserve(brain.store, brain.cfg)
        if job is None:
            state = draw.status(brain.store, cfg=brain.cfg)
            tool_event("draw", {"concept": concept}, error=f"额度：{state}")
            return {"ok": False, "error": f"现在不能画（{state}）：冷却 {brain.cfg.agent.draw_cooldown_minutes} 分钟，" + ("每天不限" if not brain.cfg.agent.draw_daily_limit else f"每天最多 {brain.cfg.agent.draw_daily_limit} 张")}
        try:
            path = await asyncio.wait_for(draw.generate(brain.cfg, concept), 300)
        except Exception as error:
            draw.finish(brain.store, job, False)
            tool_event("draw", {"concept": concept}, error=f"{type(error).__name__}: {error}"[:500])
            return {"ok": False, "error": f"{type(error).__name__}: {error}"[:500]}
        draw.finish(brain.store, job, True)
        try:
            sent = await brain.send(key, image=str(path), seen=body.get("seen"), meta={"tool": "draw"})
        except (Stale, Blocked) as error:
            tool_event("draw", {"concept": concept}, {"path": str(path)}, error=f"画好了但没发：{error}")
            return {"ok": False, "path": str(path), "error": f"画好了但没发：{error}"}
        tool_event("draw", {"concept": concept}, {"path": str(path), **sent})
        return {"ok": True, "path": str(path), **sent}

    @app.get("/api/focus/state")
    async def focus_state():
        """The one context, module by module, plus what the main loop is doing (console 主循环 tab)."""
        loop = getattr(brain.hub, "focus", None)
        if loop is None:
            return {"enabled": False}
        mind = loop.mind
        key = mind.focus
        now = time.time()
        people = loop.people(key) if key else ""
        profiles = [{"name": n, "profile": p, "updated": u} for n, p, u in brain.store.db.execute(
            "SELECT name, profile, updated FROM focus_people ORDER BY updated DESC LIMIT 20")]
        memories = [{"ts": ts, "kind": k, "chat": c, "text": t, "importance": i, "recalls": r}
                    for ts, k, c, t, i, r in brain.store.db.execute(
                        "SELECT ts, kind, chat, text, importance, recalls FROM focus_memory ORDER BY ts DESC LIMIT 30")]
        return {
            "enabled": True, "busy": loop.busy,
            "current": list(loop.current) if loop.current else None,
            "focus": list(key) if key else None,
            "focus_title": loop.tools._title(key) if key and key != ("focus", "main") else "（没开聊天）",
            "wait_until": loop.wait_until, "consecutive_waits": loop.consecutive_waits,
            "loaded_tools": list(loop.loaded_tools),
            "attending": (loop.tools._title(loop.attending) if loop.attending and now < loop.attending_until else None),
            "attending_until": loop.attending_until if loop.attending and now < loop.attending_until else None,
            "warmth": [{"person": p, "value": round(loop.memory.warmth(p), 2)}
                       for (p,) in brain.store.db.execute("SELECT person FROM focus_warmth ORDER BY ts DESC LIMIT 12")],
            "mood": round(loop.memory.mood(), 3), "mood_words": loop.memory.mood_words(),
            "pending": [{"chat": list(k), "title": (v[-1].chat_title or k[1]) if v else k[1], "count": len(v),
                         "due_in": round((loop.debouncers[k].deadline or now) - now, 1) if k in loop.debouncers else None}
                        for k, v in loop.pending.items() if v],
            "modules": {
                "identity": loop.system(),
                "people": people,
                "recalled": mind.recalled,
                "facts": [{"topic": f.topic, "conclusion": f.conclusion, "source": f.source} for f in mind.state.facts[-20:]],
                "summary": mind.state.summary,
                "episodes": [{"ts": e.ts, "chat": e.chat, "text": e.text} for e in mind.state.episodes[-40:]],
                "screen": mind.screen_text,
                "scratch": mind.state.scratch[-30:],
                "tail": loop.tail(key) if key else "",
            },
            "sizes": {"screen": len(mind.screen_text), "scratch": sum(len(json.dumps(m, ensure_ascii=False))
                                                                       for m in mind.state.scratch),
                      "episodes": sum(len(e.text) for e in mind.state.episodes)},
            "profiles": profiles, "memories": memories,
        }

    @app.get("/api/brain/timeline")
    async def timeline(since: int = 0, limit: int = 300, chat: str = ""):
        """Read-only view for the console (same loopback-only bridge as the rest of /api)."""
        events = [e for e in brain.timeline if e["seq"] > since]
        if chat:
            events = [e for e in events if chat in json.dumps(e["payload"], ensure_ascii=False)]
        return {"seq": brain.seq, "events": events[-max(1, min(limit, 2000)):]}
