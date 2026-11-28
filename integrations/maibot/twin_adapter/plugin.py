"""MaiBot adapter that rides on Twin's bridge (/api/brain) instead of talking to WeChat itself.

Twin keeps the WeChat sandbox, image descriptions, the owner's takeover and approval
rules; this plugin only moves messages: Twin's event stream in, MaiBot's replies out.
"""

from contextlib import suppress
from pathlib import Path
from typing import Any, Dict, Optional

import asyncio
import json
import time

import httpx
from maibot_sdk import HookHandler, MaiBotPlugin, MessageGateway, Tool

from .codec import inbound, outbound_parts, outbound_target
from .settings import Settings

GATEWAY = "twin_gateway"


class TwinAdapterPlugin(MaiBotPlugin):
    config_model = Settings

    def __init__(self) -> None:
        super().__init__()
        self.task: Optional[asyncio.Task] = None
        self.client: Optional[httpx.AsyncClient] = None
        self.account_id = ""
        self.ready = False
        # chat -> newest message id routed to MaiBot, and the snapshot taken when a reply starts.
        self.last_routed: Dict[str, str] = {}
        self.seen_at_reply: Dict[str, str] = {}
        self.cursor: Dict[str, Any] = {"seq": 0, "ts": 0.0}

    # -- lifecycle -------------------------------------------------------------
    async def on_load(self) -> None:
        self.cursor_path = self.ctx.paths.data_dir / "cursor.json"
        with suppress(OSError, ValueError):
            self.cursor.update(json.loads(self.cursor_path.read_text()))
        if self.config.plugin.enabled:
            self.task = asyncio.create_task(self.run())

    async def on_unload(self) -> None:
        await self.stop()

    async def on_config_update(self, scope: str, config_data: Dict[str, Any], version: str) -> None:
        if scope == "self":
            await self.stop()
            self.set_plugin_config(config_data)
            if self.config.plugin.enabled:
                self.task = asyncio.create_task(self.run())

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
            self.task = None
        if self.client is not None:
            await self.client.aclose()
            self.client = None
        await self.set_ready(False)

    def token(self) -> str:
        path = Path(self.config.twin.token_file).expanduser()
        return path.read_text().strip()

    async def set_ready(self, ready: bool) -> None:
        if not self.account_id:
            self.ready = False
            return
        accepted = await self.ctx.gateway.update_state(
            gateway_name=GATEWAY, ready=ready, platform=self.config.twin.platform,
            account_id=self.account_id, metadata={"connection": "twin_bridge"})
        self.ready = ready and bool(accepted)

    # -- inbound ---------------------------------------------------------------
    async def run(self) -> None:
        settings = self.config.twin
        while True:
            try:
                self.client = httpx.AsyncClient(base_url=settings.bridge_url,
                                                headers={"x-twin-brain-token": self.token()},
                                                timeout=httpx.Timeout(30, read=None))
                status = (await self.client.get("/api/brain/status")).raise_for_status().json()
                self.account_id = status["channels"].get(settings.platform) or ""
                if not self.account_id:
                    raise RuntimeError(f"Twin 通道 {settings.platform} 没有账号 ID（微信还没连上？）")
                await self.set_ready(True)
                self.ctx.logger.info("Twin 网关已就绪: account=%s", self.account_id)
                params = {"since": self.cursor.get("seq", 0), "since_ts": self.cursor.get("ts", 0.0)}
                async with self.client.stream("GET", "/api/brain/events", params=params) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if line.startswith("data: "):
                            await self.handle(json.loads(line[6:]))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # network / Twin restart: retry
                self.ctx.logger.warning("Twin 连接中断，%.0f 秒后重连: %s", settings.reconnect_seconds, exc)
            finally:
                await self.set_ready(False)
                if self.client is not None:
                    await self.client.aclose()
                    self.client = None
            await asyncio.sleep(settings.reconnect_seconds)

    async def handle(self, event: Dict[str, Any]) -> None:
        if event.get("type") != "message":
            return
        payload = event["payload"]
        media = None
        if payload.get("media_url") and payload.get("kind") in {"image", "sticker"} and self.client is not None:
            try:
                media = (await self.client.get(payload["media_url"])).raise_for_status().content
            except httpx.HTTPError as exc:
                self.ctx.logger.warning("取图失败 %s: %s", payload["media_url"], exc)
        message = inbound(payload, self.account_id, self.config.twin.platform, media)
        accepted = await self.ctx.gateway.route_message(
            gateway_name=GATEWAY, message=message,
            external_message_id=message["message_id"], dedupe_key=message["message_id"])
        if not payload.get("outgoing"):
            self.last_routed[str(payload["chat_id"])] = str(payload["msg_id"])
        if not accepted:
            self.ctx.logger.info("麦麦未接收消息: %s", message["message_id"])
        if event.get("seq"):
            self.cursor["seq"] = event["seq"]
        self.cursor["ts"] = max(float(self.cursor.get("ts") or 0), float(payload.get("ts") or 0))
        with suppress(OSError):
            self.cursor_path.write_text(json.dumps(self.cursor))

    # -- what the reply was written from ----------------------------------------
    @HookHandler("maisaka.replyer.before_request", name="twin_reply_snapshot",
                 description="记下开始写回复时看到的最新消息，发送时交给 Twin 复查", timeout_ms=3000)
    async def on_reply_generation(self, session_id: str = "", **kwargs: Any) -> Dict[str, Any]:
        del kwargs
        if session_id:
            with suppress(Exception):
                for stream in await self.ctx.chat.get_all_streams(platform=self.config.twin.platform):
                    if stream["session_id"] == session_id:
                        chat = stream["group_id"] if stream["is_group_session"] else stream["user_id"]
                        if chat in self.last_routed:
                            self.seen_at_reply[chat] = self.last_routed[chat]
                        break
        return {"action": "continue"}

    # -- outbound ----------------------------------------------------------------
    @MessageGateway(name=GATEWAY, route_type="duplex", platform="wechat", protocol="twin_brain",
                    description="经 Twin bridge 收发微信消息", timeout_ms=180000)
    async def send_to_twin(self, message: Dict[str, Any], route: Optional[Dict[str, Any]] = None,
                           metadata: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Dict[str, Any]:
        del route, metadata, kwargs
        if not self.ready or self.client is None:
            return {"success": False, "error": "Twin 网关尚未就绪"}
        try:
            chat, _ = outbound_target(message)
            text, images, reply_to = outbound_parts(message)
            seen = self.seen_at_reply.get(chat) or reply_to or None
            sent = []
            for index, binary in enumerate(images):
                path = self.ctx.paths.data_dir / "outbox" / f"{int(time.time() * 1000)}-{index}.png"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(binary)
                sent.append(await self.post(chat, image=str(path), seen=seen))
            if text:
                sent.append(await self.post(chat, text=text, reply_to=reply_to, seen=seen))
            if not sent:
                raise ValueError("没有可发送的内容")
            first = sent[0]
            return {"success": True, "external_message_id": f"{chat}#{first.get('msg_id') or int(time.time())}",
                    "metadata": {"twin": sent}}
        except Exception as exc:
            self.ctx.logger.warning("Twin 出站失败: %s", exc)
            return {"success": False, "error": str(exc)}

    async def post(self, chat: str, **body: Any) -> Dict[str, Any]:
        assert self.client is not None
        response = await self.client.post("/api/brain/send", json={
            "channel": self.config.twin.platform, "chat": chat, **{k: v for k, v in body.items() if v}})
        data = response.json()
        if response.status_code == 409:
            newer = "；".join(f"{m.get('sender_name')}: {m.get('rendered')}" for m in data.get("newer", [])[:5])
            raise RuntimeError(f"发送前又有新消息，这条没发：{newer}")
        if response.status_code == 423:
            raise RuntimeError(f"Twin 拒绝发送：{data.get('reason')}")
        response.raise_for_status()
        return data


def _schema(properties: Dict[str, Any], required: list) -> Dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}


class TwinToolsMixin:
    """Twin's tools for the Planner. They run inside Twin (its sandboxes and browser)."""

    async def chat_of(self, stream_id: str) -> str:
        for stream in await self.ctx.chat.get_all_streams(platform=self.config.twin.platform):
            if stream["session_id"] == stream_id:
                return stream["group_id"] if stream["is_group_session"] else stream["user_id"]
        raise ValueError("当前聊天不是 Twin 的微信会话")

    async def call(self, method: str, path: str, **kwargs: Any) -> Dict[str, Any]:
        if self.client is None:
            return {"success": False, "error": "Twin 未连接"}
        response = await self.client.request(method, path, timeout=320, **kwargs)
        if response.status_code >= 400:
            return {"success": False, "error": f"Twin {response.status_code}: {response.text[:300]}"}
        data = response.json()
        data.setdefault("success", data.get("ok", True))
        return data

    @Tool("twin_chat_history", platforms="wechat",
          description=("翻当前微信聊天的聊天记录（比上下文里更早的、或被引用的那条前后）。"
                       "有人说“看聊天记录”“上面那张图”“刚才说的”而上下文里找不到时先用它，不要叫别人重发。"
                       "图片和表情会显示成 [图片：内容描述]。"),
          parameters=_schema({
              "query": {"type": "string", "description": "关键词，空格分隔，可留空"},
              "around_msg_id": {"type": "string", "description": "想看哪条消息前后（消息编号），可留空"},
              "limit": {"type": "integer", "description": "条数，默认 30，最多 100"},
          }, []), timeout_ms=30000)
    async def twin_chat_history(self, query: str = "", around_msg_id: str = "", limit: int = 30,
                                stream_id: str = "", **kwargs: Any) -> Dict[str, Any]:
        try:
            chat = await self.chat_of(stream_id)
            params = {"chat": chat, "channel": self.config.twin.platform, "q": query,
                      "limit": max(1, min(int(limit or 30), 100))}
            if around_msg_id:
                params["around"] = around_msg_id.rsplit("#", 1)[-1]
            data = await self.call("GET", "/api/brain/history", params=params)
            lines = []
            for m in data.get("messages", []):
                when = time.strftime("%m-%d %H:%M", time.localtime(m.get("ts") or 0))
                who = "我" if m.get("outgoing") else m.get("sender_name")
                quote = f"（回复 {m['quote']}）" if m.get("quote") else ""
                lines.append(f"[{when}] #{m.get('msg_id')} {who}: {quote}{m.get('rendered')}")
            return {"success": True, "content": "\n".join(lines) or "没有找到相关记录"}
        except Exception as exc:
            return {"success": False, "error": str(exc)}

    @Tool("twin_python", description=("在隔离的 Python 沙盒里运行代码并拿到输出（没有网络、看不到主人的文件）。"
                                       "别人让你写代码、跑程序、算东西、看报错时直接用，跑完把结果或报错原样告诉对方，"
                                       "别只说“我给你写”。缺包先用 twin_pip_install。结果要 print 出来。"),
          parameters=_schema({"code": {"type": "string", "description": "完整的 Python 源码"}}, ["code"]),
          timeout_ms=40000)
    async def twin_python(self, code: str = "", **kwargs: Any) -> Dict[str, Any]:
        data = await self.call("POST", "/api/tools/python", json={"code": code})
        if data.get("ok"):
            return {"success": True, "content": data.get("output") or "（没有输出）"}
        return {"success": True, "content": f"运行出错：\n{data.get('error')}"}

    @Tool("twin_pip_install", description="给 Python 沙盒装包（只装现成 wheel），例如 scipy、sympy、matplotlib。装好后 twin_python 里就能 import。",
          parameters=_schema({"packages": {"type": "array", "items": {"type": "string"},
                                           "description": "包名，最多 10 个，可带版本如 numpy==2.3"}}, ["packages"]),
          timeout_ms=320000)
    async def twin_pip_install(self, packages: Optional[list] = None, **kwargs: Any) -> Dict[str, Any]:
        data = await self.call("POST", "/api/tools/python/install", json={"packages": packages or []})
        return {"success": bool(data.get("ok")), "content": data.get("output") or data.get("error")}

    @Tool("twin_python_reset", description="把 Python 沙盒环境重置成干净的（删掉装过的包）。环境坏了或者装错包时用。",
          parameters=_schema({}, []), timeout_ms=60000)
    async def twin_python_reset(self, **kwargs: Any) -> Dict[str, Any]:
        data = await self.call("POST", "/api/tools/python/reset", json={})
        return {"success": True, "content": data.get("output")}

    @Tool("twin_web_lookup", description=("用浏览器上网查东西（搜索并读网页原文），返回来源和原文摘录。"
                                           "别人问你不确定的事实、新闻、链接内容时用；查到再说，查不到就说没查到。"),
          parameters=_schema({"query": {"type": "string", "description": "要查的问题"},
                              "url": {"type": "string", "description": "如果有具体网址，从这里开始读"}}, ["query"]),
          timeout_ms=260000)
    async def twin_web_lookup(self, query: str = "", url: str = "", **kwargs: Any) -> Dict[str, Any]:
        data = await self.call("POST", "/api/tools/browse", json={"query": query, "url": url})
        finding = data.get("finding")
        if finding:
            return {"success": True, "content": f"来源：{finding['source']}\n原文：{finding['quote']}"}
        return {"success": True, "content": f"没查到：{data.get('error')}"}

    @Tool("twin_draw_meme", platforms="wechat",
          description=("画一张梗图直接发到当前聊天。只在有人明确想看，或者大家把一个梗聊出了具体画面时用，"
                       "别画太多（30 分钟最多一张，一天最多四张）。concept 用一句话写清画面和笑点。"),
          parameters=_schema({"concept": {"type": "string", "description": "画面和笑点，一句话"}}, ["concept"]),
          timeout_ms=320000)
    async def twin_draw_meme(self, concept: str = "", stream_id: str = "", **kwargs: Any) -> Dict[str, Any]:
        try:
            chat = await self.chat_of(stream_id)
        except Exception as exc:
            return {"success": False, "error": str(exc)}
        data = await self.call("POST", "/api/tools/draw", json={
            "channel": self.config.twin.platform, "chat": chat, "concept": concept,
            "seen": self.last_routed.get(chat)})
        return {"success": bool(data.get("ok")), "content": "已画好并发出" if data.get("ok") else data.get("error")}


TwinAdapterPlugin = type("TwinAdapterPlugin", (TwinToolsMixin, TwinAdapterPlugin), {})


def create_plugin() -> TwinAdapterPlugin:
    return TwinAdapterPlugin()
