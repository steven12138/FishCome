"""HTTP + SSE API over one Bot, for bots written in any language.

    wxkit serve --instance sandbox:agent --port 8790 [--token SECRET]

    GET  /                      login page: QR code + status, refreshes itself
    GET  /status                {instance, logged_in, user, scan:{status,url}}
    GET  /login/qr              {status, url}            GET /login/qr.png   the QR as PNG
    GET  /events                Server-Sent Events: scan, login, logout, ready, message, error
    GET  /contacts?q=           [{id, name, alias, type}]    GET /rooms?q=
    GET  /chats?limit=          the chat list (unread, last summary)
    GET  /chats/{id}/messages?limit=&after=
    GET  /media/{chat}/{msg_id}[?quality=hd|thumb]   the file of an image/video/sticker/file message
    POST /send                  {"to": "<id, remark or nickname>", "text": "..."}
    POST /send/image            {"to": ..., "path": "/local/file.jpg"}  or multipart (to, file)

Messages in /events and /chats/*/messages have the shape of ``Message.to_dict()``.
"""

import asyncio
import json
from contextlib import asynccontextmanager

from .client import Bot, FileBox, Message
from .errors import DeliveryError, NativeError
from .instance import Instance
from .qr import ScanStatus, confirm_login, render_png, switch_account

LOGIN_PAGE = """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>wxkit 登录</title>
<style>body{font:16px system-ui;margin:0;display:grid;place-items:center;min-height:100vh;background:#f4f4f4;color:#222}
main{background:#fff;padding:24px 28px;border-radius:12px;text-align:center;box-shadow:0 2px 12px #0001}
img{width:260px;height:260px;image-rendering:pixelated}p{color:#666;margin:.4em 0}
@media(prefers-color-scheme:dark){body{background:#151515;color:#eee}main{background:#222}p{color:#aaa}}</style></head>
<body><main><h3 id="t">__LABEL__</h3><div id="q"></div><p id="s">…</p></main><script>
const text={Waiting:"用手机微信扫码登录",Scanned:"已扫码，请在手机上确认",Timeout:"二维码可能已过期：在窗口里点一下二维码刷新",
Confirmed:"已登录",Cancel:"微信没有在运行",Unknown:"等待二维码（窗口上若是“进入微信”，点它并在手机确认）"};
let last="";async function tick(){try{const r=await fetch("status"__Q__);const j=await r.json();
const st=j.scan.status;document.getElementById("s").textContent=j.logged_in?("已登录："+(j.user?.name||j.user?.id)):(text[st]||st);
const q=document.getElementById("q");if(!j.logged_in&&j.scan.url){if(j.scan.url!==last){q.innerHTML='<img src="login/qr.png?u='+encodeURIComponent(j.scan.url)+'__A__">';last=j.scan.url}}
else{q.innerHTML="";last=""}}catch(e){document.getElementById("s").textContent="连接失败"}}
tick();setInterval(tick,2000)</script></body></html>"""


def create_app(instance: Instance | str = "host", token: str = "", bot: Bot | None = None):
    from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
    from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

    bot = bot or Bot(instance)
    listeners: set[asyncio.Queue] = set()

    def publish(event: str, data):
        for queue in list(listeners):
            if queue.qsize() < 1000:
                queue.put_nowait((event, data))

    bot.on("scan", lambda url, status, state: publish("scan", {"status": status.name, "url": url}))
    bot.on("login", lambda user: publish("login", {"id": user.id, "name": user.display_name()}))
    bot.on("logout", lambda user: publish("logout", {"id": user.id}))
    bot.on("ready", lambda: publish("ready", {}))
    bot.on("error", lambda error: publish("error", {"error": str(error)}))
    bot.on("message", lambda msg: publish("message", msg.to_dict()))

    @asynccontextmanager
    async def lifespan(_app):
        await bot.start()
        try:
            yield
        finally:
            await bot.stop()

    app = FastAPI(title="wxkit", lifespan=lifespan)

    def auth(request: Request):
        if not token:
            return
        supplied = request.headers.get("authorization", "").removeprefix("Bearer ").strip() \
            or request.query_params.get("token", "")
        if supplied != token:
            raise HTTPException(401, "token required")

    guard = [Depends(auth)]

    @app.exception_handler(NativeError)
    async def native_error(_request, error: NativeError):
        return JSONResponse({"error": str(error)}, status_code=503)

    @app.exception_handler(DeliveryError)
    async def delivery_error(_request, error: DeliveryError):
        return JSONResponse({"error": str(error), "code": error.code, "sent": error.sent}, status_code=409)

    def user():
        if not bot.is_logged_in():
            return None
        me = bot.user_self()
        return {"id": me.id, "name": me.display_name()}

    @app.get("/", response_class=HTMLResponse, dependencies=guard)
    async def page(request: Request):
        query = f"?token={token}" if token else ""
        return LOGIN_PAGE.replace("__LABEL__", bot.instance.label).replace("__Q__", f'+"{query}"' if query else "") \
            .replace("__A__", f"&token={token}" if token else "")

    @app.get("/status", dependencies=guard)
    async def status():
        state = bot.login_state
        return {"instance": bot.instance.label, "running": bot.instance.running(),
                "logged_in": bot.is_logged_in(), "user": user(),
                "scan": {"status": ScanStatus(state.status).name, "url": state.url}}

    @app.get("/login/qr", dependencies=guard)
    async def login_qr():
        state = bot.login_state
        return {"status": ScanStatus(state.status).name, "url": state.url}

    @app.get("/login/qr.png", dependencies=guard)
    async def login_qr_png():
        state = bot.login_state
        if not state.url:
            raise HTTPException(404, f"没有二维码（{ScanStatus(state.status).name}）")
        return Response(await asyncio.to_thread(render_png, state.url), media_type="image/png",
                        headers={"Cache-Control": "no-store"})

    @app.post("/login/confirm", dependencies=guard)
    async def login_confirm():
        """Remembered account: click "Log In", then confirm on the phone."""
        return {"clicked": await asyncio.to_thread(confirm_login, bot.instance)}

    @app.post("/login/switch", dependencies=guard)
    async def login_switch():
        """Click "Switch Account": the window shows a QR code (GET /login/qr)."""
        return {"clicked": await asyncio.to_thread(switch_account, bot.instance)}

    @app.get("/events", dependencies=guard)
    async def events(request: Request):
        queue: asyncio.Queue = asyncio.Queue()
        listeners.add(queue)
        state = bot.login_state
        queue.put_nowait(("scan", {"status": ScanStatus(state.status).name, "url": state.url}))

        async def stream():
            try:
                while not await request.is_disconnected():
                    try:
                        event, data = await asyncio.wait_for(queue.get(), 15)
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    yield f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            finally:
                listeners.discard(queue)
        return StreamingResponse(stream(), media_type="text/event-stream")

    def need_login():
        if not bot.is_logged_in():
            raise HTTPException(409, "还没有登录：打开 / 扫码")

    @app.get("/contacts", dependencies=guard)
    async def contacts(q: str = ""):
        need_login()
        items = await bot.Contact.find_all()
        return [{"id": c.id, "name": c.name(), "alias": c.alias(), "type": c.type().name}
                for c in items if not q or q in c.display_name() or q in c.id]

    @app.get("/rooms", dependencies=guard)
    async def rooms(q: str = ""):
        need_login()
        return [{"id": r.id, "topic": r.topic()} for r in await bot.Room.find_all() if not q or q in r.topic()]

    @app.get("/chats", dependencies=guard)
    async def chats(limit: int = 100):
        need_login()
        return await bot.chats(min(max(1, limit), 2000))

    @app.get("/chats/{chat}/messages", dependencies=guard)
    async def chat_messages(chat: str, limit: int = 50, after: int | None = None):
        need_login()
        return [m.to_dict() for m in await bot.messages(chat, min(max(1, limit), 5000), after)]

    async def find_message(chat: str, msg_id: str) -> Message:
        for message in await bot.messages(chat, 5000):
            if message.id == msg_id:
                return message
        raise HTTPException(404, "这条消息不在微信当前加载的范围内")

    @app.post("/chats/{chat}/messages/{msg_id}/transcribe", dependencies=guard)
    async def transcribe(chat: str, msg_id: str):
        """WeChat's own speech-to-text for a voice message."""
        need_login()
        message = await find_message(chat, msg_id)
        try:
            text = await message.to_text()
        except TypeError as error:
            raise HTTPException(400, str(error)) from error
        return {"id": msg_id, "text": text}

    @app.get("/media/{chat}/{msg_id}", dependencies=guard)
    async def media(chat: str, msg_id: str, quality: str = "hd"):
        need_login()
        message = await find_message(chat, msg_id)
        try:
            if quality == "thumb":
                box = await message.to_image().thumbnail()
            else:
                box = await message.to_file_box()
        except TypeError as error:
            raise HTTPException(400, str(error)) from error
        return Response(box.to_bytes(), media_type=box.mimetype,
                        headers={"Content-Disposition": f'inline; filename="{box.name}"'})

    async def target(to: str):
        need_login()
        found = await bot.find(to)
        if found is None:
            raise HTTPException(404, f"找不到联系人或群 {to}")
        return found

    @app.post("/send", dependencies=guard)
    async def send(body: dict):
        to, text = str(body.get("to", "")), str(body.get("text", ""))
        if not to or not text.strip():
            raise HTTPException(400, "需要 to 和 text")
        sent = await (await target(to)).say(text)
        return {"ok": True, "message": sent.to_dict() if sent else None}

    @app.post("/send/image", dependencies=guard)
    async def send_image(request: Request):
        if request.headers.get("content-type", "").startswith("multipart/"):
            form = await request.form()
            to, upload = str(form.get("to", "")), form.get("file")
            if not upload:
                raise HTTPException(400, "需要 file")
            box = FileBox.from_bytes(await upload.read(), upload.filename or "image.jpg")
        else:
            body = await request.json()
            to = str(body.get("to", ""))
            try:
                box = FileBox.from_file(body.get("path", ""))
            except FileNotFoundError as error:
                raise HTTPException(400, f"找不到文件 {error}") from error
        sent = await (await target(to)).say(box)
        return {"ok": True, "message": sent.to_dict() if sent else None}

    del File, Form, UploadFile      # multipart handled by request.form()
    return app
