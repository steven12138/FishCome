"""OpenAI-compatible bridge so a mature chat UI (Open WebUI) can drive Twin.

Each HTTP request seeds the `api` chat with the client's prior messages, injects
the latest user message into the same Hub used by WeChat, waits for the turn to
finish, and returns the agent's bubbles.  The full decision chain is returned as
`reasoning_content`, which Open WebUI renders in its collapsible thinking panel.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import re
import shutil
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs
from uuid import uuid4

import tomllib
import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse

from .config import Config
from .events import Message
from .hub import Hub
from .memory.store import Store
from . import settings
from .llm import build_llm
from .netguard import loopback, refuse

MEDIA_NAME = re.compile(r"[0-9a-f]{32}(?:_t|_v)?(?:_w)?\.jpg|generated_[0-9a-f]{32}\.png")

MODEL_ID = "twin"
MAX_STAGE_CHARS = 24000
STAGE_TITLES = {
    "turn_start": "触发", "scene": "观察到的场景", "rhythm": "节奏",
    "decide_shortcut": "规则短路", "decide_request": "决策输入",
    "decide_response": "决策模型原始输出", "decide_parsed": "候选、校验与选择",
    "group_context": "整段群聊判断",
    "decide_error": "决策解析错误", "wait": "复判等待",
    "express_request": "表达输入", "express_response": "表达模型原始输出",
    "vision_input": "视觉附件", "vision_fallback": "改用图片描述",
    "express_bubbles": "筛选后的气泡", "express_skipped": "表达跳过",
    "tool": "工具调用", "tool_result": "工具结果",
    "delivery": "发送", "delivery_skipped": "发送跳过",
    "turn_end": "本轮结束", "error": "错误", "cat_voice_retry": "猫娘语气重写", "self_review": "发送前自审", "llm_call": "模型调用", "core_request": "这轮看到的东西", "core_step": "想和动作", "core_fallback": "改用普通流程", "voice": "按本人口吻改写",
    "meme_pick": "挑表情", "planner_request": "看到的上下文（一份）", "planner_response": "想法和动作", "reply_request": "嘴：写出要说的话",
    "gem_instinct": "主人的第一反应（微调模型，已停用）", "gem_translate": "微调模型：用主人的说法说出来",
}


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(part.get("text", "")) for part in content
            if isinstance(part, dict) and part.get("type") == "text")
    return ""


def _clip(value: Any, limit: int = MAX_STAGE_CHARS) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
    if len(text) > limit:
        return text[:limit] + f"\n…（截断，原文 {len(text)} 字符）"
    return text


def format_stage(stage: dict) -> str:
    """Turn one trace stage into compact Markdown for reasoning_content."""
    name = stage.get("stage", "")
    p = stage.get("payload") or {}
    title = STAGE_TITLES.get(name, name)
    lines = [f"### {title}"]
    if name == "turn_start":
        for message in p.get("batch", []):
            from .events import render
            lines.append(f"- **{message.get('sender_name') or message.get('sender_id')}**: "
                         f"{render(message.get('kind', 'text'), message.get('text', ''))}")
    elif name == "scene":
        data = p.get("data") or {}
        lines.append(f"- 本人样本 **{p.get('owner_samples', 0)}** 条；"
                     f"历史 {len(data.get('history', []))} 条；"
                     f"示例 {len(data.get('examples', []))} 条；"
                     f"气氛 {data.get('prior_tone', 'neutral')}")
        lines += ["```json", _clip(data), "```"]
    elif name == "rhythm":
        lines.append(f"- 目标延迟 {p.get('latency_due')}s；历史延迟样本 {p.get('style_latencies', [])}")
    elif name == "decide_shortcut":
        lines.append(f"- {p.get('reason')}")
        lines += ["```json", _clip(p.get("decision")), "```"]
    elif name == "decide_request":
        lines.append(f"- model: `{p.get('model')}`；followup: `{p.get('followup')}`")
        lines += ["**system prompt**", "```text", _clip(p.get("system", "")), "```"]
        lines += ["**user prompt**", "```json", _clip(p.get("prompt", "")), "```"]
    elif name in {"decide_response", "express_response"} and p.get("fallback_errors"):
        lines.append(f"- 主模型失败，改用 `{p.get('model_used')}`：")
        lines += [f"  - {e}" for e in p["fallback_errors"]]
        if p.get("reasoning"):
            lines += ["**reasoning_content**", "```text", _clip(p["reasoning"]), "```"]
        lines += ["**raw output**", "```text", _clip(p.get("raw", "")), "```"]
    elif name == "planner_request":
        lines.append(f"- 第 {p.get('round', 0) + 1} 轮 · 可用工具：{', '.join(p.get('tools', []))}")
        if p.get("memes"):
            lines.append(f"- 推荐的表情：{'、'.join(f'#{i}' for i in p['memes'])}")
        for m in p.get("messages", []):
            role = {"system": "设定", "user": "看到的", "assistant": "我", "tool": "工具结果"}.get(m.get("role"), m.get("role"))
            body = m.get("content") or ""
            if m.get("tool_calls"):
                body += "\n→ " + "\n→ ".join(f"{c['function']['name']}({c['function'].get('arguments', '')})"
                                               for c in m["tool_calls"])
            lines += [f"**{role}**", "```text", _clip(body, 8000), "```"]
    elif name == "planner_response":
        lines.append(f"- 用时 {p.get('seconds')}s" + (f" · 模型 {p['model']}" if p.get("model") else ""))
        for error in p.get("fallback_errors") or []:
            lines.append(f"- 先试了但失败：{_clip(error, 200)}")
        if p.get("content"):
            lines += ["```text", _clip(p["content"]), "```"]
        for c in p.get("calls", []):
            lines.append(f"- → `{c.get('name')}` {_clip(c.get('args', ''), 1200)}")
    elif name == "reply_request":
        lines.append(f"- 篇幅 {p.get('style')} · 参考本人原话 {p.get('examples', 0)} 条{' · 猫娘' if p.get('cat_mode') else ''}"
                     + (f" · 模型 {p['writer']}" if p.get("writer") else ""))
        lines += ["**局面分析**", "```text", _clip(p.get("analyze", "")), "```"]
        lines += ["**嘴的输出**", "```text", _clip(p.get("raw", "")), "```"]
        for line in p.get("lines", []):
            lines.append(f"- {line}")
    elif name in {"gem_instinct", "gem_translate"} or (name == "reply_request" and p.get("writer") == "gem"):
        usage = p.get("usage") or {}
        lines.append(f"- 微调模型 {p.get('version', '')} · {p.get('mode', '')} · {p.get('seconds')}s"
                     f" · 输入 {usage.get('prompt_tokens')} token（缓存 {usage.get('cached_tokens')}）"
                     f" · 图片 {p.get('images', 0)} 张")
        if p.get("meaning"):
            lines += ["**要说的意思**", "```text", _clip(p["meaning"]), "```"]
        lines += ["**模型原样输出**", "```text", _clip(p.get("raw", "")), "```"]
        if p.get("skip"):
            lines.append("- → 不接话")
        for line, gap in zip(p.get("lines", []), p.get("gaps", [])):
            lines.append(f"- {'' if gap is None else f'[+{gap}s] '}{line}")
        if p.get("dropped"):
            lines.append(f"- 丢掉（发不了）：{'、'.join(p['dropped'])}")
        if p.get("check"):
            lines.append(f"- 检查：{p['check']}")
        for r in p.get("rejected") or []:
            lines += [f"- 没用的一稿（{r.get('check') or '—'}）", "```text", _clip(r.get("raw", "")), "```"]
        if p.get("prompt"):
            lines += ["**它看到的（图片略）**", "```text",
                      _clip("\n\n".join(f"[{m['role']}]\n{m['content']}" for m in p["prompt"]), 8000), "```"]
    elif name == "decide_response":
        if p.get("reasoning"):
            lines += ["**reasoning_content**", "```text", _clip(p["reasoning"]), "```"]
        lines += ["**raw output**", "```text", _clip(p.get("raw", "")), "```"]
    elif name == "decide_parsed":
        chosen = p.get("chosen")
        if chosen:
            lines.append(f"- 选择 **{chosen.get('action')}**，意愿 **{chosen.get('strength')}/5**，"
                         f"focus `{chosen.get('focus')}`")
        else:
            lines.append("- 没有有效候选")
        if p.get("fallback"):
            lines.append(f"- 回退：{p['fallback']}")
        lines += ["**通过校验的候选**", "```json", _clip(p.get("valid", [])), "```"]
        if p.get("ignored"):
            lines += ["**被丢弃的候选**", "```json", _clip(p.get("ignored", [])), "```"]
    elif name == "decide_error":
        lines += ["```text", _clip(p.get("error", "")), "```"]
        lines += ["**raw output**", "```text", _clip(p.get("raw", "")), "```"]
    elif name == "wait":
        lines.append(f"- 等待 {p.get('seconds')}s 后复判")
    elif name == "express_request":
        lines += ["**prompt**", "```json", _clip(p.get("prompt", {})), "```"]
    elif name == "express_response":
        if p.get("reasoning"):
            lines += ["**reasoning_content**", "```text", _clip(p["reasoning"]), "```"]
        lines += ["**raw output**", "```text", _clip(p.get("raw", "")), "```"]
    elif name == "express_bubbles":
        lines.append(f"- 保留 {len(p.get('lines', []))} 条（上限 {p.get('limit')}）")
        for line in p.get("lines", []):
            lines.append(f"- {line}")
    elif name == "express_skipped":
        lines.append(f"- {p.get('reason')}")
    elif name == "tool":
        args = {k: v for k, v in (p.get("args") or {}).items() if k != "tool"}
        lines.append(f"- 翻资料 `{p.get('name')}` {json.dumps(args, ensure_ascii=False) if args else ''}")
    elif name == "tool_result" and p.get("tool") and "result" in p:
        lines.append(f"- `{p['tool']}` {json.dumps(p.get('args', {}), ensure_ascii=False)[:200]}")
        lines += ["```json", _clip(p.get("result"), 4000), "```"]
    elif name == "tool_result":
        lines += ["```json", _clip(p), "```"]
    elif name == "delivery":
        lines.append(f"- 第 {int(p.get('index', 0)) + 1} 条（{p.get('outcome')}）：{p.get('text', '')}")
    elif name == "delivery_skipped":
        lines.append(f"- 跳过第 {int(p.get('index', 0)) + 1} 条：{p.get('reason')}；{p.get('text', '')}")
    elif name == "core_request":
        lines += ["**输入**", "```json", _clip(p.get("prompt", ""), 12000), "```"]
    elif name == "core_step":
        if p.get("reasoning"):
            lines += ["**思考**", "```text", _clip(p["reasoning"], 4000), "```"]
        if p.get("content"):
            lines.append(f"- 说：{p['content'][:300]}")
        for c in p.get("calls", []):
            lines.append(f"- 调用 `{c['name']}` {c['args'][:300]}")
    elif name == "llm_call":
        lines.append(f"- {p.get('label', '')}" + (f"（{p.get('seconds')}s）" if p.get("seconds") else ""))
        lines += ["**system**", "```text", _clip(p.get("system", ""), 4000), "```"]
        lines += ["**input**", "```json", _clip(p.get("prompt", ""), 8000), "```"]
        if p.get("reasoning"):
            lines += ["**reasoning**", "```text", _clip(p["reasoning"]), "```"]
        lines += ["**raw output**", "```text", _clip(p.get("raw") or p.get("error", "")), "```"]
    elif name == "voice":
        lines.append(f"- 原稿：{' / '.join(p.get('before', []))}")
        lines.append(f"- 改成：{' / '.join(p.get('after', []))}")
    elif name == "self_review":
        verdict = {"send": "通过，照发", "edit": "改了再发", "drop": "不发"}.get(p.get("verdict"), p.get("verdict"))
        lines.append(f"- {verdict}" + (f"：{p.get('why')}" if p.get("why") else ""))
        if p.get("before"):
            lines.append(f"- 原稿：{' / '.join(p['before'])}")
            lines.append(f"- 改成：{' / '.join(p.get('after', []))}")
        if p.get("draft"):
            lines.append(f"- 没发的草稿：{' / '.join(p['draft'])}")
    elif name == "turn_end":
        lines.append(f"- 状态：`{p.get('status')}`；动作：`{p.get('action', '')}`"
                     + (f"；发出 {p.get('sent')} 条" if p.get("sent") is not None else ""))
    elif name == "error":
        lines += ["```text", _clip(f"{p.get('type')}: {p.get('message')}"), "```"]
        if p.get("draft"):
            lines += ["**尝试发送的内容**", "```text", _clip(p["draft"]), "```"]
        if p.get("sent_chunks"):
            lines.append(f"- 本条已确认发出的分段数：{p['sent_chunks']}")
    else:
        lines += ["```json", _clip(p), "```"]
    return "\n".join(lines) + "\n\n"


class Bridge:
    def __init__(self, cfg: Config, store: Store, hub: Hub):
        self.cfg, self.store, self.hub = cfg, store, hub
        self.created = time.time()
        self._vnc = None
        self._vnc_deadline = 0.0
        self._vnc_lock = asyncio.Lock()
        self._vnc_expiry = None
        self.app = FastAPI(title="Twin OpenAI bridge", version="0.2")
        self.app.router.add_event_handler("shutdown", self._stop_vnc)
        self.app.get("/health")(self.health)
        self.app.get("/v1/models")(self.models)
        self.app.post("/v1/chat/completions")(self.chat)
        self.app.get("/open")(self.open_webui)
        self.app.get("/config")(self.config_page)
        self.app.post("/config")(self.save_config)
        # Control surface for the takeover / preview UI.
        self.app.get("/api/inbox")(self.api_inbox)
        self.app.get("/api/chat")(self.api_chat)
        self.app.post("/api/takeover/decide")(self.api_decide)
        self.app.post("/api/takeover")(self.api_takeover)
        self.app.post("/api/takeover/clock")(self.api_takeover_clock)
        self.app.post("/api/cat_mode")(self.api_cat_mode)
        self.app.get("/api/memory_blocks")(self.api_memory_blocks)
        self.app.post("/api/memory_blocks")(self.api_memory_blocks_set)
        self.app.post("/api/memory_tidy")(self.api_memory_tidy)
        self.app.post("/api/send_mode")(self.api_send_mode)
        self.app.post("/api/resume")(self.api_resume)
        self.app.post("/api/reply")(self.api_reply)
        self.app.post("/api/send_image")(self.api_send_image)
        self.app.post("/api/sync_history")(self.api_sync_history)
        self.app.post("/api/preview/send")(self.api_preview_send)
        self.app.post("/api/preview/discard")(self.api_preview_discard)
        self.app.post("/api/remember")(self.api_remember)
        self.app.post("/api/wake")(self.api_wake)
        self.app.post("/api/engage")(self.api_engage)
        self.app.get("/api/blacklist")(self.api_blacklist)
        self.app.post("/api/blacklist")(self.api_blacklist_set)
        self.app.get("/api/life")(self.api_life)
        self.app.get("/api/media/{name}")(self.api_media)
        self.app.get("/api/memes")(self.api_memes)
        self.app.post("/api/memes")(self.api_memes_set)
        self.app.get("/api/memes/{meme_id}/image")(self.api_meme_image)
        self.app.get("/api/stream")(self.api_stream)
        self.app.post("/api/alerts/ack")(self.api_ack_alert)
        self.app.post("/api/dry_run")(self.api_dry_run)
        self.app.get("/api/turn")(self.api_turn)
        self.app.get("/api/status")(self.api_status)
        self.app.get("/api/usage")(self.api_usage)
        self.app.get("/api/settings")(self.api_settings)
        self.app.get("/api/initiative")(self.api_initiative)
        self.app.post("/api/initiative")(self.api_initiative_set)
        self.app.post("/api/initiative/summarize")(self.api_initiative_summarize)
        self.app.get("/api/llm/providers")(self.api_providers)
        self.app.post("/api/llm/providers")(self.api_providers_set)
        self.app.post("/api/llm/providers/test")(self.api_providers_test)
        self.app.post("/api/llm/ping")(self.api_llm_ping)
        self.app.get("/api/gem")(self.api_gem)
        self.app.post("/api/gem")(self.api_gem_action)
        self.app.get("/api/wechat/sandbox")(self.api_wechat_sandbox)
        self.app.post("/api/wechat/sandbox")(self.api_wechat_sandbox_action)
        self.app.get("/api/wechat/qr.png")(self.api_wechat_qr)
        self.app.get("/api/wechat/screen.png")(self.api_wechat_screen)
        self.app.get("/api/telegram")(self.api_telegram)
        self.app.post("/api/telegram")(self.api_telegram_action)
        from .brain import mount as mount_brain
        mount_brain(self.app, hub.brain)
        self.app.post("/api/settings")(self.api_save_settings)
        self.app.middleware("http")(self._guard)
        # The console (console/web, React): static files at /, after every API route so those win.
        console = Path(os.environ.get("TWIN_CONSOLE_DIR") or Path(__file__).resolve().parents[2] / "console" / "dist")
        if (console / "index.html").exists():
            from fastapi.staticfiles import StaticFiles
            self.app.get("/twin")(lambda: RedirectResponse("/#chats", status_code=303))   # old bookmark
            self.app.mount("/", StaticFiles(directory=console, html=True), name="console")

    async def _guard(self, request: Request, call_next):
        """Only serve loopback clients and refuse cross-site writes.

        The bridge can flip `dry_run` and drive real WeChat sends, so a page on
        another site must not be able to POST here (CSRF), and a rebound DNS
        name must not be able to read it (Host check). Server-to-server calls
        from Open WebUI carry no Origin header and pass.
        """
        origin = request.headers.get("origin")
        reason = refuse(request.method, request.headers.get("host"),
                        origin, request.headers.get("referer"))
        if reason:
            return JSONResponse({"error": reason}, status_code=403)
        # The forked Open WebUI on :3000 calls /api/* from the browser. Only
        # loopback origins get CORS headers; no cookies are involved.
        cors = {"Access-Control-Allow-Origin": origin, "Vary": "Origin",
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type",
                "Access-Control-Max-Age": "600"} if origin and loopback(origin) else {}
        if request.method == "OPTIONS" and cors:
            return Response(status_code=204, headers=cors)
        response = await call_next(request)
        response.headers.update(cors)
        return response

    # -- control API ---------------------------------------------------------
    @staticmethod
    async def _body(request: Request) -> dict:
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            body = None
        if not isinstance(body, dict):
            raise ValueError("JSON object body required")
        return body

    def _key(self, body: dict) -> tuple[str, str]:
        channel, chat = str(body.get("channel") or ""), str(body.get("chat") or "")
        if channel not in self.hub.channels or not chat:
            raise ValueError("unknown channel/chat")
        return channel, chat

    async def _control(self, request: Request, action):
        try:
            body = await self._body(request)
            result = await action(body)
        except (ValueError, KeyError) as error:
            return JSONResponse({"ok": False, "error": str(error)}, status_code=400)
        except Exception as error:  # channel/native failures are reported, not raised
            return JSONResponse({"ok": False, "error": f"{type(error).__name__}: {error}"}, status_code=502)
        return JSONResponse({"ok": True, **(result or {})})

    def preview_only(self):
        real = [c for name, c in self.hub.channels.items() if name not in self.store.SYNTHETIC]
        return bool(real) and all(getattr(c, "preview_only", False) for c in real)

    async def api_inbox(self):
        gate = self.hub.gate
        if gate:
            gate.watch()
        return {"chats": self.hub.inbox(), "takeover": gate.snapshot() if gate else None,
                "dry_run": self.cfg.agent.dry_run, "preview_only": self.preview_only(), "time": time.time(),
                "channels": self._channel_statuses(),
                "setup_needed": not self.cfg.agent.setup_done,
                "errors": self.store.recent_errors(3, since=time.time() - 600),
                "paused_for": round(max(0.0, self.hub.mind.paused_until - time.time())),
                "alerts": self.store.owner_alerts(True, 10),
                "doing": self.hub.life.describe() if getattr(self.hub, "life", None) else {}}

    async def api_chat(self, channel: str, chat: str, limit: int = 60):
        from .group import batch_group_turn

        key = self._key({"channel": channel, "chat": chat})
        store = self.store
        conversation = self.hub.agent.conversation
        memory = conversation.recent(key)
        grouped = batch_group_turn(self.cfg, Message(channel, chat, "", "", "", "", is_group=chat.endswith("@chatroom")))
        turns = store.db.execute(
            "SELECT ts, focus, action, outcome, strength, tone, cue, turn_id FROM turns "
            "WHERE channel=? AND chat=? ORDER BY rowid DESC LIMIT 30", key).fetchall()
        group_contexts = store.db.execute(
            "SELECT turn_id, ts, payload FROM traces WHERE rowid IN ("
            "SELECT MAX(rowid) FROM traces WHERE channel=? AND chat=? AND stage='group_context' GROUP BY turn_id"
            ") ORDER BY rowid DESC LIMIT 20", key).fetchall() if grouped else []
        return {
            "messages": [asdict(m) for m in store.recent(key, max(1, min(limit, 5000)))],
            "previews": [asdict(m) for m in store.preview_history(key, 20)],
            "turns": [dict(zip(("ts", "focus", "action", "outcome", "strength", "tone", "cue", "turn_id"), r))
                      for r in reversed(turns)],
            "group_policy": "conversation" if grouped else None,
            "short_term": {
                "summary": conversation.summary(key, memory[0].ts) if memory else "",
                "recent": [asdict(m) for m in memory],
            },
            "group_contexts": [{"turn_id": turn_id, "ts": ts, **json.loads(payload)}
                               for turn_id, ts, payload in group_contexts],
            "relevance": [] if grouped else store.relevance(key, 20),
            "impression": store.impression(key),
            "muted_until": store.muted_until(key) or None,
            "send_mode": store.send_mode(key), "preview": self.hub.is_preview(*key),
            "owner_paused_until": store.owner_paused_until(key) or None,
            **self.hub.takeover_clock(key),
        }

    async def api_decide(self, request: Request):
        async def act(body):
            if not self.hub.gate or not self.hub.gate.decide(str(body.get("id")), str(body.get("action"))):
                raise ValueError("no such pending message (already decided or timed out)")
        return await self._control(request, act)

    async def api_takeover(self, request: Request):
        async def act(body):
            minutes = body.get("minutes")
            self.hub.owner_typing(self._key(body), float(minutes) if minutes is not None else None)
            return {"muted_until": self.store.muted_until(self._key(body))}
        return await self._control(request, act)

    async def api_takeover_clock(self, request: Request):
        async def act(body):
            key = self._key(body)
            if not self.hub.channels[key[0]].allows(key[1]):
                raise ValueError("该会话不在处理范围内")
            seconds = body.get("seconds")
            if seconds is not None and (type(seconds) not in (float, int) or not 0 <= seconds <= 86400):
                raise ValueError("接管时长必须在 0 到 86400 秒之间")
            self.store.set_takeover_clock(key, seconds)
            return self.hub.takeover_clock(key)
        return await self._control(request, act)

    async def api_send_mode(self, request: Request):
        """Per chat: let the agent send on its own ('auto'), require approval ('preview'), or follow the global switch."""
        async def act(body):
            key = self._key(body)
            mode = body.get("mode")
            if mode in ("default", "", None):
                mode = None
            if mode not in (None, "auto", "preview"):
                raise ValueError("mode 必须是 auto、preview 或 default")
            if key[0] in self.store.SYNTHETIC or not self.hub.channels[key[0]].allows(key[1]):
                raise ValueError("这个聊天不在 agent 能管的范围内")
            self.store.set_send_mode(key, mode)
            return {"send_mode": mode, "preview": self.hub.sync_send_mode(key)}
        return await self._control(request, act)

    async def api_cat_mode(self, request: Request):
        async def act(body):
            key = self._key(body)
            if (key[0] != "wechat" or key[1].endswith("@chatroom") or key[1].startswith("unmatched:")
                    or not self.hub.channels[key[0]].allows(key[1])):
                raise ValueError("猫娘模式只适用于范围内的微信私聊")
            enabled = body.get("enabled")
            if type(enabled) is not bool:
                raise ValueError("enabled 必须是 true 或 false")
            if enabled and not self.cfg.wechat.cat_mode_enabled:
                raise ValueError("微信设置已关闭猫娘模式")
            now = self.store.set_cat_mode(key, enabled)
            return {"enabled": enabled,
                    "until": now + self.cfg.wechat.cat_mode_minutes * 60 if enabled else None}
        return await self._control(request, act)

    def _focus_memory(self):
        focus = getattr(self.hub, "focus", None)
        if focus is None:
            raise ValueError("记忆块只在 focus 主循环里有")
        return focus.memory

    async def api_memory_blocks(self):
        """Standing rules per person / group, and my own: what the agent carries into every chat."""
        try:
            memory = self._focus_memory()
        except ValueError as error:
            return JSONResponse({"ok": False, "error": str(error)}, status_code=400)
        names = {}
        for row in memory.blocks():
            scope = row["scope"]
            if scope.startswith("person:"):
                person = scope.split(":", 1)[1]
                found = self.store.db.execute(
                    "SELECT json_extract(payload,'$.sender_name') FROM messages WHERE json_extract(payload,'$.sender_id')=? "
                    "ORDER BY ts DESC LIMIT 1", (person,)).fetchone()
                names[scope] = (found[0] if found and found[0] else person)
            elif scope.startswith("chat:"):
                channel, _, chat = scope.split(":", 1)[1].partition("|")
                last = self.store.recent((channel, chat), 1)
                names[scope] = (last[-1].chat_title if last else "") or chat
            else:
                names[scope] = "我自己"
        focus = self.hub.focus
        consolidated = []
        for chat, through in self.store.db.execute("SELECT chat, through FROM focus_consolidated ORDER BY through DESC"):
            channel, _, cid = chat.partition("|")
            last = self.store.recent((channel, cid), 1)
            consolidated.append({"chat": chat, "name": (last[-1].chat_title if last else "") or cid, "through": through})
        embedder = focus.embedder
        vectors = dict(self.store.db.execute("SELECT kind, count(*) FROM focus_vectors GROUP BY kind").fetchall()) \
            if embedder is not None else {}
        return {"ok": True, "blocks": [{**row, "name": names.get(row["scope"], row["scope"])}
                                       for row in memory.blocks()],
                "consolidated": consolidated, "tidy_minutes": self.cfg.mind.consolidate_idle_minutes,
                "tidying": bool(memory._consolidating), "last_tidy": memory.last_consolidation or None,
                "embeddings": {"enabled": embedder is not None, "model": self.cfg.mind.embed_model,
                               "ready": bool(embedder and embedder.ready), "failed": embedder.failed if embedder else "",
                               "vectors": vectors}}

    async def api_memory_tidy(self, request: Request):
        """Run the idle-time pass now (owner's button), on chats with something new since last time."""
        async def act(body):
            focus = self.hub.focus
            if focus is None:
                raise ValueError("记忆块只在 focus 主循环里有")
            if focus.memory._consolidating:
                return {"started": False, "note": "正在整理"}
            focus.memory.last_consolidation = 0.0
            now = time.time()
            chats = [(c, i) for c, i in self.store.db.execute(
                "SELECT channel, chat FROM messages WHERE ts > ? GROUP BY channel, chat ORDER BY max(ts) DESC LIMIT 40",
                (now - 2 * 86400,)).fetchall()
                if c not in self.store.SYNTHETIC and focus.tools._allowed((c, i))]
            focus.memory.maybe_consolidate(chats, float("inf"), max(0.01, self.cfg.mind.consolidate_idle_minutes or 1),
                                           owner_ids=self.cfg.agent.owner_ids)
            if focus.embedder is not None:
                focus.memory._spawn(focus.memory.sync_vectors())
            return {"started": bool(focus.memory._consolidating)}
        return await self._control(request, act)

    async def api_memory_blocks_set(self, request: Request):
        """{scope, label?, items: [...]} replaces a block (owner edit: the idle pass keeps these)."""
        async def act(body):
            memory = self._focus_memory()
            scope = str(body.get("scope") or "").strip()
            if not (scope == "self" or scope.startswith(("person:", "chat:"))):
                raise ValueError("scope 只能是 self、person:<id> 或 chat:<channel>|<chat>")
            label = str(body.get("label") or ("persona" if scope == "self" else "rules"))
            items = body.get("items")
            if not isinstance(items, list):
                raise ValueError("items 必须是列表")
            memory.set_block(scope, items, label, by="owner")
            self.hub.focus._people_key = None
            return {"items": memory.block(scope, label)}
        return await self._control(request, act)

    async def api_initiative(self):
        """Every WeChat chat in scope, and whether the agent may start a topic there by itself."""
        from . import initiative as init
        cfg, store = self.cfg, self.store
        current = init.mode(cfg)
        chosen = init.chosen_chats(cfg)
        own_account = bool(cfg.agent.self_identity.strip())
        channel = self.hub.channels.get("wechat")
        now = time.time()
        rows = store.db.execute(
            "SELECT chat, max(ts), sum(CASE WHEN json_extract(payload,'$.by_agent') THEN 1 ELSE 0 END), "
            "max(CASE WHEN json_extract(payload,'$.by_agent') THEN ts END), "
            "sum(CASE WHEN json_extract(payload,'$.outgoing') THEN 1 ELSE 0 END) "
            "FROM messages WHERE channel='wechat' GROUP BY chat ORDER BY max(ts) DESC LIMIT 400").fetchall()
        chats = []
        for chat, last, mine, mine_last, outgoing in rows:
            if channel is None or not channel.allows(chat) or chat == cfg.wechat.sandbox_chat:
                continue
            recent = store.recent(("wechat", chat), 1)
            title = (recent[-1].chat_title if recent else "") or chat
            group = chat.endswith("@chatroom")
            listed = chat in chosen or " ".join(title.split()) in chosen
            # What auto mode would do (the timing rules — quiet for a while, not just spoken — come on top).
            if group:
                auto = own_account and bool(mine_last) and now - mine_last < 3 * 86400
                why = "最近 3 天在群里说过话" if auto else ("没在这个群说过话" if not mine_last else "3 天没在这个群说话了")
            else:
                auto = bool(outgoing)
                why = "聊过的人" if auto else "还没跟这个人说过话"
            muted = store.muted(("wechat", chat))
            allowed = (current == "auto" and auto) or (current == "list" and listed)
            memory = getattr(self.hub.focus, "memory", None) if self.hub.focus else None
            likes = memory.interests_meta(("wechat", chat)) if memory else {"items": [], "updated": None, "by": ""}
            chats.append({"chat": chat, "title": title, "group": group, "last": last, "agent_lines": mine or 0,
                          "listed": listed, "auto": auto, "auto_why": why, "allowed": allowed and not muted,
                          "muted": muted, "owner": chat in set(cfg.agent.owner_ids),
                          "interests": likes["items"], "interests_by": likes["by"],
                          "interests_updated": likes["updated"]})
        initiative = getattr(self.hub, "initiative", None)
        return {"mode": current, "chats": chats, "listed_unknown": sorted(
                    x for x in chosen if not any(x in (c["chat"], " ".join(c["title"].split())) for c in chats)),
                "per_day": initiative.per_day if initiative else 0,
                "sent_today": len(initiative.sent) if initiative else 0,
                "log": (initiative.log[-20:] if initiative else [])}

    async def api_initiative_set(self, request: Request):
        """{mode} and/or {chat, allowed}: change the owner's choice (saved to config.toml)."""
        async def act(body):
            from . import initiative as init
            updates = {}
            if "mode" in body:
                if body["mode"] not in ("auto", "list", "off"):
                    raise ValueError("mode 只能是 auto / list / off")
                updates["initiative_mode"] = body["mode"]
                if body["mode"] == "list" and not init.chosen_chats(self.cfg) and "chat" not in body:
                    # Switching to the list with nothing on it: start from what auto mode would pick.
                    current = await self.api_initiative()
                    updates["initiative_chats"] = [c["chat"] for c in current["chats"] if c["auto"]]
            if "chat" in body and "allowed" in body:
                chat = str(body["chat"]).strip()
                if not chat:
                    raise ValueError("chat 不能为空")
                recent = self.store.recent(("wechat", chat), 1)
                title = " ".join(((recent[-1].chat_title if recent else "") or "").split())
                items = [x for x in self.cfg.agent.initiative_chats
                         if " ".join(str(x).split()) not in (chat, title)]
                if body.get("allowed"):
                    items.append(chat)          # stored by id: titles change
                updates["initiative_chats"] = items
            if "interests" in body:
                chat = str(body.get("chat") or "").strip()
                items = body["interests"]
                if not chat or not isinstance(items, list):
                    raise ValueError("interests 要带 chat，而且是列表")
                memory = self._focus_memory()
                memory.set_block(memory.chat_scope(("wechat", chat)), [str(x) for x in items], "interests", by="owner")
                updates.pop("initiative_chats", None)
            if updates:
                self.update_settings({"agent": updates})
            elif "interests" not in body:
                raise ValueError("没有要改的")
            return await self.api_initiative()
        return await self._control(request, act)

    async def api_initiative_summarize(self, request: Request):
        """{chat}: summarize what that chat likes to talk about now (overwrites an owner edit: the owner
        asked). {all: true}: every chat in the list without an owner edit, in the background."""
        async def act(body):
            memory = self._focus_memory()
            if body.get("all"):
                chats = [c["chat"] for c in (await self.api_initiative())["chats"] if c["interests_by"] != "owner"]

                async def run():
                    for chat in chats:
                        try:
                            await memory.summarize_interests(("wechat", chat))
                        except Exception as error:
                            logging.getLogger(__name__).info("interest summary %s: %s", chat, error)
                memory._spawn(run())
                return {"started": len(chats)}
            chat = str(body.get("chat") or "").strip()
            if not chat:
                raise ValueError("chat 不能为空")
            items = await memory.summarize_interests(("wechat", chat), force=True)
            return {"interests": items}
        return await self._control(request, act)

    # -- OpenAI-compatible services the owner adds in the console -----------------------------------
    def _providers_view(self) -> dict:
        from .llm import services
        used = {"主循环": services.explicit(self.cfg, self.cfg.llm.focus_backend),
                "写回复": services.explicit(self.cfg, self.cfg.llm.writer_backend),
                "后台": services.explicit(self.cfg, self.cfg.llm.backend, "backend")}
        return {"providers": services.view(self.cfg), "used": used,
                "fallback": [services.explicit(self.cfg, v, "fallback") for v in self.cfg.llm.fallback]}

    async def api_providers(self):
        return self._providers_view()

    async def api_providers_set(self, request: Request):
        """{providers: [...]} — the whole list, built-ins included. Built-ins keep their name and only
        change models (and DeepSeek's key); custom ones are {name, base_url, api_key?, models}. A
        missing/empty api_key keeps the saved one, so the console never needs to see keys."""
        from .llm import services
        async def act(body):
            items = body.get("providers")
            if not isinstance(items, list):
                raise ValueError("providers 要是列表")
            old = {p.get("name"): p for p in self.cfg.llm.providers or [] if isinstance(p, dict)}
            reserved = set(settings.BACKENDS)
            clean, names, builtin = [], set(), dict(self.cfg.llm.services or {})
            offered: dict[str, list[str]] = {}
            for item in items:
                if not isinstance(item, dict):
                    raise ValueError("每个服务要是一个对象")
                name = str(item.get("name") or "").strip()
                models = list(dict.fromkeys(str(m).strip() for m in item.get("models") or [] if str(m).strip()))
                key = str(item.get("api_key") or "").strip()
                if name in services.BUILTIN:
                    entry = dict(builtin.get(name) or {})
                    entry["models"] = models
                    if key and services.BUILTIN[name].get("key_env"):
                        entry["api_key"] = key
                    builtin[name] = entry
                    offered[name] = models or services.models(self.cfg, name)
                    continue
                if not re.fullmatch(r"[\w\-.\u4e00-\u9fff]{1,40}", name):
                    raise ValueError(f"服务名 {name!r} 只能用字母、数字、中文、- _ .（不能有冒号和空格）")
                if name in reserved or name in names:
                    raise ValueError(f"服务名 {name!r} 和内置的或别的服务重名了")
                url = str(item.get("base_url") or "").strip().rstrip("/")
                if not re.match(r"^https?://", url):
                    raise ValueError(f"{name} 的地址要以 http:// 或 https:// 开头（一般以 /v1 结尾）")
                if not key:
                    before = old.get(str(item.get("previous_name") or name)) or {}
                    key = str(before.get("api_key") or "")
                entry = {"name": name, "base_url": url, "models": models}
                if key:
                    entry["api_key"] = key
                clean.append(entry)
                names.add(name)
                offered[name] = models
            # Nothing a role still points at may disappear: the service, or the model it names.
            gone = []
            for value in services.in_use(self.cfg):
                service, _, model = value.partition(":")
                if service in old and service not in names:
                    gone.append(value)
                elif service in offered and model and offered[service] and model not in offered[service]:
                    gone.append(value)
            if gone:
                raise ValueError(f"还在用的不能删：{'、'.join(gone)}（先在「谁来干什么」里换掉）")
            values = {"providers": clean, "services": builtin}
            if offered.get("deepseek"):
                values["deepseek_model"] = offered["deepseek"][0]    # DeepSeek as the automatic fallback
            settings.persist(self.cfg.root, {"llm": values})
            self.cfg.llm.providers, self.cfg.llm.services = clean, builtin
            self.cfg.llm.deepseek_model = values.get("deepseek_model", self.cfg.llm.deepseek_model)
            self._swap_agent_llm(build_llm(self.cfg))
            if getattr(self.hub, "focus", None) is not None:
                self.hub.focus.reload_models()
            return self._providers_view()
        return await self._control(request, act)

    async def api_llm_ping(self, request: Request):
        """{value: "service:model"}: one tiny real call, to see that it answers and how fast. Errors come
        back as {ok: true, answered: false, error} so the console can show them next to the model."""
        from .llm import _backend, services
        async def act(body):
            value = services.explicit(self.cfg, str(body.get("value") or "").strip(), "fallback")
            if not value:
                raise ValueError("没有选模型")
            ok, why = services.ready(self.cfg, value)
            if not ok:
                return {"answered": False, "error": why}
            started = time.monotonic()
            try:
                llm = _backend(self.cfg, value, "", "low")
                reply = await asyncio.wait_for(llm.complete("只回复一个字：好", "在吗"), 60)
            except Exception as error:
                return {"answered": False, "error": f"{type(error).__name__}: {error}"[:300],
                        "ms": round((time.monotonic() - started) * 1000)}
            return {"answered": True, "reply": str(reply).strip()[:40], "ms": round((time.monotonic() - started) * 1000)}
        return await self._control(request, act)

    def _gem(self):
        gem = getattr(getattr(self.hub, "focus", None), "gem", None)
        if gem is None:
            raise ValueError("微调模型只在 focus 主循环里可用")
        return gem

    async def api_gem(self):
        """The fine-tuned model (docs/FINETUNE.md): switch, version, files, process, health."""
        try:
            return {"ok": True, **(await self._gem().status())}
        except ValueError as error:
            return {"ok": False, "error": str(error)}

    async def api_gem_action(self, request: Request):
        """{action: "try", channel, chat, meaning?}: what it would say in that chat now — nothing is
        sent. {action: "restart"}: reload the local server (e.g. after replacing the model file)."""
        async def act(body):
            gem = self._gem()
            action = str(body.get("action") or "")
            if action == "restart":
                await asyncio.to_thread(gem.stop)
                return {"result": await asyncio.to_thread(gem.sync)}
            if action != "try":
                raise ValueError("action 只能是 try / restart")
            if not gem.opts.enabled:
                raise ValueError("先在上面打开「用微调模型写回复」")
            if not await gem.ready():
                raise ValueError("模型服务还没准备好（刚打开要等十几秒加载）")
            key = (str(body.get("channel") or "wechat"), str(body.get("chat") or ""))
            if not key[1]:
                raise ValueError("选一个聊天")
            meaning = "" if gem.v1 else str(body.get("meaning") or "").strip()[:1000]
            if not gem.v1 and not meaning:
                return JSONResponse({"error": "v2 只做改写：写一句要说的意思"}, status_code=400)
            lines, plan, trace = await gem.write(key, meaning=meaning)
            return {"lines": lines, "gaps": plan.get("gaps"), "stickers": {str(k): Path(v).name for k, v in
                                                                         (plan.get("stickers") or {}).items()},
                    "raw": trace["raw"], "skip": trace["skip"], "mode": trace["mode"],
                    "seconds": trace["seconds"], "usage": trace["usage"], "dropped": trace["dropped"],
                    "prompt": trace["prompt"]}
        return await self._control(request, act)

    async def api_providers_test(self, request: Request):
        """{name} or {base_url, api_key}: list the service's models (GET /models). Built-ins without
        a model list (subscription, CLIs) report whether they can answer."""
        from .llm import services
        async def act(body):
            name = str(body.get("name") or "")
            spec = services.BUILTIN.get(name)
            if spec and spec["kind"] != "api":
                ok, why = services.status(self.cfg, name)
                if not ok:
                    raise ValueError(why)
                return {"models": [], "note": "可以用"}
            saved = next((p for p in self.cfg.llm.providers or [] if isinstance(p, dict) and p.get("name") == name), {})
            url = str(body.get("base_url") or saved.get("base_url") or (spec or {}).get("base_url") or "").rstrip("/")
            key = str(body.get("api_key") or saved.get("api_key") or (self.cfg.secret(spec["key_env"]) if spec else "") or "")
            if not re.match(r"^https?://", url):
                raise ValueError("地址要以 http:// 或 https:// 开头")
            async with httpx.AsyncClient(timeout=15) as client:
                response = await client.get(url + "/models", headers={"Authorization": f"Bearer {key}"} if key else {})
            if response.status_code >= 400:
                raise ValueError(f"{response.status_code}：{response.text[:200]}")
            data = response.json()
            ids = [m.get("id") for m in (data.get("data") if isinstance(data, dict) else data) or [] if isinstance(m, dict)]
            return {"models": sorted(i for i in ids if i)[:300]}
        return await self._control(request, act)

    # -- Telegram: app keys, login and on/off from the console (channels/telegram_setup.py) ----------
    async def api_telegram(self):
        if self.hub.telegram is None:
            return JSONResponse({"ok": False, "error": "这个进程不管 Telegram（用 twin api 启动）"}, status_code=400)
        return self.hub.telegram.status()

    async def api_telegram_action(self, request: Request):
        async def act(body):
            if self.hub.telegram is None:
                raise ValueError("这个进程不管 Telegram（用 twin api 启动）")
            return await self.hub.telegram.action(body)
        return await self._control(request, act)

    # -- the WeChat client itself (wxkit sandbox): status, login, start/stop, screen -------------------
    def _sandbox(self):
        instance = str(self.cfg.wechat.instance or "host")
        if not instance.startswith("sandbox:"):
            raise ValueError("这个 profile 用的是本机微信（host），不是 wxkit 沙盒，不在这里管")
        from wxkit.sandbox import Sandbox
        return Sandbox(instance.split(":", 1)[1])

    def _sandbox_view(self) -> dict:
        from wxkit.qr import login_qr
        box = self._sandbox()
        status = box.status()
        active = self._vnc is not None and all(proc.poll() is None for proc in self._vnc.procs)
        status["vnc_port"] = self._vnc.vnc_port if active else 0
        status["novnc_port"] = self._vnc.novnc_port if active else 0
        config = box.config()
        login = {"status": "not_running"}
        if status["running"]:
            try:
                qr = login_qr(box.instance)
                login = {"status": qr.status.name.lower(), "has_qr": bool(qr.url), "button": qr.button,
                         "source": qr.source}
            except Exception as error:
                login = {"status": "unknown", "error": f"{type(error).__name__}: {error}"[:200]}
        from wxkit import launcher
        return {"sandbox": status, "login": login,
                "config": {"display": config.display, "launcher": config.launcher, "screen": config.screen,
                           "vnc_port": config.vnc_port, "novnc_port": config.novnc_port,
                           "vnc_listen": config.vnc_listen},
                "container": launcher.in_container(),
                "can_virtual": bool(shutil.which("Xvfb")), "can_vnc": bool(shutil.which("x11vnc")),
                "can_novnc": bool(shutil.which("websockify")) and launcher.NOVNC_WEB.exists(),
                "novnc_public": os.environ.get("WXKIT_NOVNC_URL", "")}

    async def api_wechat_sandbox(self):
        try:
            return await asyncio.to_thread(self._sandbox_view)
        except ValueError as error:
            return JSONResponse({"ok": False, "error": str(error)}, status_code=400)

    async def _stop_vnc(self):
        async with self._vnc_lock:
            if self._vnc_expiry is not None:
                if self._vnc_expiry is not asyncio.current_task():
                    self._vnc_expiry.cancel()
                self._vnc_expiry = None
            if self._vnc is not None:
                await asyncio.to_thread(self._vnc.stop_vnc)
                self._vnc = None
            self._vnc_deadline = 0.0

    async def _expire_vnc(self):
        while self._vnc is not None:
            await asyncio.sleep(10)
            if time.monotonic() >= self._vnc_deadline:
                await self._stop_vnc()
                return

    async def _start_vnc(self, box):
        from wxkit.launcher import VirtualScreen
        async with self._vnc_lock:
            if self._vnc is not None and any(proc.poll() is not None for proc in self._vnc.procs):
                await asyncio.to_thread(self._vnc.stop_vnc)
                self._vnc = None
            if self._vnc is None:
                status = await asyncio.to_thread(box.status)
                if not status["running"] or status["display"] != "virtual" or not status["x_display"]:
                    raise ValueError("微信没有在虚拟屏幕运行")
                config = box.config()
                if not config.vnc_port or not config.novnc_port:
                    raise ValueError("请先在启动设置中填写 VNC 和 noVNC 端口")
                screen = VirtualScreen(config.screen, config.vnc_port, config.novnc_port, config.vnc_listen)
                screen.number = int(status["x_display"].lstrip(":"))
                try:
                    await asyncio.to_thread(screen.start_vnc)
                except Exception:
                    await asyncio.to_thread(screen.stop_vnc)
                    raise
                self._vnc = screen
                if self._vnc_expiry is not None:
                    self._vnc_expiry.cancel()
                self._vnc_expiry = asyncio.create_task(self._expire_vnc())
            self._vnc_deadline = time.monotonic() + 30

    async def api_wechat_sandbox_action(self, request: Request):
        """Manage the sandbox and its temporary VNC session."""
        async def act(body):
            box = self._sandbox()
            if isinstance(body.get("config"), dict):
                config = box.config()
                values = body["config"]
                choices = {"display": ("auto", "host", "virtual"), "launcher": ("auto", "system", "bwrap", "direct")}
                for key, allowed in choices.items():
                    if key in values:
                        if values[key] not in allowed:
                            raise ValueError(f"{key} 只能是 {' / '.join(allowed)}")
                        setattr(config, key, values[key])
                for key in ("vnc_port", "novnc_port"):
                    if key in values:
                        port = int(values[key] or 0)
                        if port and not 1024 <= port <= 65535:
                            raise ValueError(f"{key} 要在 1024–65535 之间，0 = 关")
                        setattr(config, key, port)
                if "screen" in values:
                    if not re.fullmatch(r"\d{3,4}x\d{3,4}", str(values["screen"])):
                        raise ValueError("screen 形如 1280x860")
                    config.screen = str(values["screen"])
                box.save_config(config)
            action = body.get("action")
            if action:
                from wxkit import qr
                if action == "vnc_start":
                    await self._start_vnc(box)
                elif action == "vnc_heartbeat":
                    if self._vnc is None or any(proc.poll() is not None for proc in self._vnc.procs):
                        await self._stop_vnc()
                        raise ValueError("VNC 会话已结束")
                    self._vnc_deadline = time.monotonic() + 30
                elif action == "vnc_stop":
                    await self._stop_vnc()
                elif action == "start":
                    await asyncio.to_thread(box.start)
                elif action == "stop":
                    await self._stop_vnc()
                    await asyncio.to_thread(box.stop)
                elif action == "restart":
                    await self._stop_vnc()
                    await asyncio.to_thread(box.stop)
                    await asyncio.to_thread(box.start)
                elif action == "click_login":
                    await asyncio.to_thread(qr.confirm_login, box.instance)
                elif action == "switch_account":
                    await asyncio.to_thread(qr.switch_account, box.instance)
                else:
                    raise ValueError("不支持的微信操作")
            return await asyncio.to_thread(self._sandbox_view)
        return await self._control(request, act)

    async def api_wechat_qr(self):
        """The current login QR as PNG (404 when there is none: logged in, or not showing one)."""
        from wxkit.qr import login_qr
        try:
            qr = await asyncio.to_thread(login_qr, self._sandbox().instance, True)
        except ValueError as error:
            return JSONResponse({"ok": False, "error": str(error)}, status_code=400)
        if not qr.url:
            return JSONResponse({"ok": False, "error": "现在没有二维码"}, status_code=404)
        return Response(qr.png(8), media_type="image/png", headers={"Cache-Control": "no-store"})

    async def api_wechat_screen(self):
        """What the virtual screen shows right now (PNG), for a quick look without VNC."""
        from wxkit import launcher
        try:
            display = self._sandbox().state().get("x_display")
        except ValueError as error:
            return JSONResponse({"ok": False, "error": str(error)}, status_code=400)
        if not display:
            return JSONResponse({"ok": False, "error": "这个沙盒没在用虚拟屏幕"}, status_code=404)
        import tempfile
        with tempfile.TemporaryDirectory() as directory:
            try:
                path = await asyncio.to_thread(launcher.screenshot, display, Path(directory) / "screen.png")
                data = path.read_bytes()
            except Exception as error:
                return JSONResponse({"ok": False, "error": f"截屏失败：{error}"}, status_code=500)
        return Response(data, media_type="image/png", headers={"Cache-Control": "no-store"})

    async def api_resume(self, request: Request):
        async def act(body):
            self.hub.resume(self._key(body))
        return await self._control(request, act)

    async def api_reply(self, request: Request):
        async def act(body):
            text = str(body.get("text") or "").strip()
            if not text or len(text) > 2000:
                raise ValueError("text must be 1-2000 characters")
            receipt = await self.hub.reply_as_owner(self._key(body), text)
            return {"message": asdict(receipt)}
        return await self._control(request, act)

    async def api_send_image(self, request: Request):
        """{channel, chat, path}: the owner sends a local picture (jpg/png/gif/webp)."""
        async def act(body):
            path = str(body.get("path") or "").strip()
            if not path:
                raise ValueError("path is required")
            receipt = await self.hub.image_as_owner(self._key(body), path)
            return {"message": asdict(receipt)}
        return await self._control(request, act)

    async def api_preview_send(self, request: Request):
        async def act(body):
            text = body.get("text")
            receipt = await self.hub.send_preview(self._key(body), str(body.get("id") or ""),
                                                  str(text) if text is not None else None)
            return {"message": asdict(receipt)}
        return await self._control(request, act)

    async def api_preview_discard(self, request: Request):
        async def act(body):
            self.hub.discard_preview(self._key(body), str(body["id"]) if body.get("id") else None)
        return await self._control(request, act)

    async def api_remember(self, request: Request):
        async def act(body):
            text = await self.hub.agent.reflect(self._key(body), force=True)
            return {"impression": text}
        return await self._control(request, act)

    async def api_ack_alert(self, request: Request):
        async def act(body):
            self.store.ack_alert(int(body["id"]) if body.get("id") is not None else None)
        return await self._control(request, act)

    def _shelf(self):
        focus = getattr(self.hub, "focus", None)
        return getattr(focus, "shelf", None)

    async def api_memes(self):
        """The sticker shelf: what was received in chats, kept on purpose, or drawn."""
        shelf = self._shelf()
        if shelf is None:
            return {"memes": [], "available": False}
        from .focus.emoji import SOURCES
        items = shelf.listing()
        return {"available": True, "sources": SOURCES, "rest_hours": 6,
                "memes": [{k: v for k, v in m.items() if k != "path"} | {"image": f"/api/memes/{m['id']}/image"}
                          for m in items]}

    async def api_memes_set(self, request: Request):
        async def act(body):
            shelf = self._shelf()
            if shelf is None:
                raise ValueError("表情库还没准备好")
            meme_id = int(body["id"])
            if body.get("delete"):
                files = shelf.remove(meme_id)
                if files is None:
                    raise ValueError(f"没有表情 #{meme_id}")
                return {"deleted": meme_id, "files": files}
            if body.get("renote"):
                meme = shelf.get(meme_id)
                if not meme:
                    raise ValueError(f"没有表情 #{meme_id}")
                notes = await shelf.annotate(self.hub.focus.memory.llm, [meme], overwrite=True)
                if meme_id not in notes:
                    raise ValueError("模型这次没写出来，稍后再试")
                return {"id": meme_id, "note": notes[meme_id], "note_by": "ai"}
            if not shelf.set_note(meme_id, str(body.get("note") or "")):
                raise ValueError(f"没有表情 #{meme_id}")
            return {"id": meme_id}
        return await self._control(request, act)

    async def api_meme_image(self, meme_id: int):
        """A shelf picture by id; only files inside data/media are served."""
        shelf = self._shelf()
        meme = shelf.get(int(meme_id)) if shelf else None
        if not meme:
            return Response(status_code=404)
        media = (self.cfg.data_dir / "media").resolve()
        path = Path(meme["path"]).resolve()
        if media not in path.parents or not path.is_file():
            return Response(status_code=404)
        return FileResponse(path, headers={"Cache-Control": "max-age=86400"})

    async def api_stream(self, limit: int = 150):
        """The agent's single train of thought: summary, open promises and the raw recent entries."""
        stream = self.hub.stream
        rows = self.store.db.execute(
            "SELECT id, ts, kind, title, text FROM stream ORDER BY id DESC LIMIT ?", (max(1, min(limit, 500)),)).fetchall()
        # Intentions in the order the agent sees them (docs/INTENTIONS.md §6), and the ones that ended lately.
        return {"summary": stream.summary(), "open_threads": stream.agenda(), "closed_threads": stream.history(),
                "now": time.time(),
                "in_context": len(stream.recent()),
                "entries": [{"id": i, "ts": ts, "kind": k, "chat": t, "text": x} for i, ts, k, t, x in reversed(rows)]}

    async def api_sync_history(self, request: Request):
        async def act(body):
            key = self._key(body)
            channel = self.hub.channels.get(key[0])
            if not channel or not hasattr(channel, "sync_loaded"):
                raise ValueError("这个通道不能同步历史")
            if not channel.allows(key[1]):
                raise ValueError("该会话不在处理范围内")
            return await channel.sync_loaded(key[1])
        return await self._control(request, act)

    async def api_media(self, name: str):
        """A picture from ``data/media`` with a filename assigned by Twin."""
        if not MEDIA_NAME.fullmatch(name):
            return Response(status_code=404)
        path = self.cfg.data_dir / "media" / name
        if not path.is_file():
            return Response(status_code=404)
        return FileResponse(path, headers={"Cache-Control": "max-age=86400"})

    async def api_life(self):
        """The agent's own day: current activity, timeline, browsing, initiatives, attention."""
        hub, store = self.hub, self.store
        findings = []
        for topic, ts, payload in store.db.execute(
                "SELECT topic, ts, payload FROM findings ORDER BY ts DESC LIMIT 15"):
            try:
                data = json.loads(payload)
            except (TypeError, json.JSONDecodeError):
                data = {}
            findings.append({"topic": topic, "ts": ts, "quote": str(data.get("quote", ""))[:300],
                             "source": data.get("source", ""), "next": data.get("next_question", "")})
        life = getattr(hub, "life", None)
        initiative = getattr(hub, "initiative", None)
        turns = []
        for turn_id, started in store.db.execute(
                "SELECT turn_id, min(ts) AS t FROM traces WHERE channel='life' GROUP BY turn_id "
                "ORDER BY t DESC LIMIT 60").fetchall():
            stages = store.traces(turn_id)
            start = next((t["payload"] for t in stages if t["stage"] == "turn_start"), {})
            end = next((t["payload"] for t in stages if t["stage"] == "turn_end"), {})
            if not end and time.time() - started > 900:
                continue      # abandoned (process stopped mid-step): not part of the day
            turns.append({"turn_id": turn_id, "ts": started, "kind": start.get("life", ""),
                          "reason": start.get("reason", ""), "summary": end.get("summary", "进行中…"),
                          "steps": sum(1 for t in stages if t["stage"] == "llm_call")})
        return {
            "turns": turns,
            "life": life.snapshot() if life else None,
            "initiative": {"log": initiative.log[-40:] if initiative else [],
                           "per_day": initiative.per_day if initiative else 0},
            "findings": findings,
            "mind": hub.mind.snapshot(),
            "interests": hub.agent.topics()[:12],
        }

    async def api_engage(self, request: Request):
        """Owner asks the agent to take part in a group's discussion for N minutes (0 = stop)."""
        async def act(body):
            until = self.hub.engage(self._key(body), float(body.get("minutes", 30)))
            return {"engaged_until": until or None}
        return await self._control(request, act)

    async def api_blacklist(self):
        return {"chats": self.store.blocked_chats()}

    async def api_blacklist_set(self, request: Request):
        """{channel, chat, blocked: true|false, title?}: blacklist a chat for good, or undo it."""
        async def act(body):
            key = self._key(body)
            if body.get("blocked", True):
                moved = self.hub.block(key, str(body.get("title") or ""))
            else:
                moved = self.hub.unblock(key)
            return {"moved": moved, "chats": self.store.blocked_chats()}
        return await self._control(request, act)

    async def api_wake(self, request: Request):
        async def act(body):
            message = self.hub.wake(self._key(body))
            return {"message": asdict(message)}
        return await self._control(request, act)

    async def api_dry_run(self, request: Request):
        """Owner flips preview mode from the UI; persisted to config.toml."""
        async def act(body):
            if not isinstance(body.get("dry_run"), bool):
                raise ValueError("dry_run must be true or false")
            self.update_settings({"agent": {"dry_run": body["dry_run"]}})
            return {"dry_run": self.cfg.agent.dry_run}
        return await self._control(request, act)

    async def api_settings(self):
        return {**settings.describe(self.cfg), "models": settings.models_overview(self.cfg, self.hub),
                "chains": settings.chain_state(self.hub)}

    async def api_save_settings(self, request: Request):
        async def act(body):
            result = self.update_settings(body.get("settings", body))
            return {"changed": result.changed, "restart": result.restart, **settings.describe(self.cfg),
                    "models": settings.models_overview(self.cfg, self.hub), "chains": settings.chain_state(self.hub)}
        return await self._control(request, act)

    def _swap_agent_llm(self, llm):
        """Put a rebuilt background model inside the agent's existing usage meter, so its calls keep
        being recorded and everything holding the meter switches on the next call."""
        from .llm.usage import MeteredLLM
        meter = self.hub.agent.llm
        if isinstance(meter, MeteredLLM):
            meter.llm, meter.name = llm, getattr(llm, "name", "llm")
        else:
            self.hub.agent.llm = MeteredLLM(llm, self.store, kind="agent")
            if loop := getattr(self.hub, "focus", None):
                self.hub.agent.llm.sink = lambda record: loop.event("model", record)

    def update_settings(self, updates: dict) -> settings.Applied:
        """Validate, save to config.toml, then apply to the running agent."""
        checked = settings.validate(updates, self.cfg)
        if "llm" in checked.values:
            # Build the new backend first so a bad choice changes nothing.
            llm = build_llm(replace(self.cfg, llm=replace(self.cfg.llm, **checked.values["llm"])))
        settings.persist(self.cfg.root, checked.values)
        result = settings.apply(self.cfg, updates)
        if self.hub.telegram is not None and any(name.startswith("telegram.") for name in result.changed):
            asyncio.create_task(self.hub.telegram.restart())    # new reply chats / news channels, no restart
        if any(name.startswith("llm.") for name in result.changed):
            self._swap_agent_llm(llm)
            focus = getattr(self.hub, "focus", None)
            if focus is not None:
                focus.reload_models()      # thinking / writing switch on the next call
        if any(name.startswith("gem.") for name in result.changed):
            gem = getattr(getattr(self.hub, "focus", None), "gem", None)
            if gem is not None:
                # load / stop the local model in the background; replies use it once it answers /health
                asyncio.create_task(asyncio.to_thread(gem.sync))
        if self.hub.gate:
            self.hub.gate.hold_seconds = self.cfg.wechat.confirm_seconds
            for key in self.hub.gate.pending:
                self.hub.sync_send_mode(key)
        for key, actor in self.hub.sessions.items():
            if key[0] in self.store.SYNTHETIC:
                continue
            self.hub.sync_send_mode(key)
            contact = self.cfg.contacts.get(":".join(key), {})
            actor.rhythm.options = self.cfg.rhythm | contact.get("rhythm", {})
        return result

    async def api_turn(self, id: str):
        traces = self.store.traces(id)
        if traces and not any(t["stage"] == "turn_end" for t in traces):
            error = next((t for t in reversed(traces) if t["stage"] == "error"), None)
            if error or traces[0]["ts"] < self.created:
                traces.append({"stage": "turn_end", "ts": traces[-1]["ts"],
                               "payload": {"status": "error" if error else "interrupted"}})
        stages = [{"stage": t["stage"], "ts": t["ts"], "title": STAGE_TITLES.get(t["stage"], t["stage"]),
                   "markdown": format_stage(t).split("\n", 1)[-1].strip()} for t in traces]
        return {"turn_id": id, "stages": stages,
                "text": "".join(format_stage(stage) for stage in traces)}

    def _channel_statuses(self):
        channels = []
        for name, channel in self.hub.channels.items():
            if name in self.store.SYNTHETIC:
                continue
            info = channel.status() if hasattr(channel, "status") else {}
            if error := self.hub.channel_errors.get(name):
                info.update(ready=False, error=error)
            channels.append({"name": name, **info})
        return channels

    async def api_status(self):
        channels = self._channel_statuses()
        llm = self.cfg.llm
        gate = self.hub.gate
        focus = self.hub.focus
        return {
            "dry_run": self.cfg.agent.dry_run,
            "preview_only": self.preview_only(),
            "owner_name": self.cfg.agent.owner_name,
            "llm": {"backend": llm.backend, "model": llm.selected_model, "effort": llm.selected_effort},
            **({"focus_models": {"planner": focus.llm.name, "writer": focus.writer.name,
                                 "planner_effort": llm.focus_effort}} if focus else {}),
            "takeover_minutes": self.cfg.agent.takeover_minutes,
            "confirm_seconds": gate.hold_seconds if gate else 0,
            "groups": {"mode": self.cfg.groups.mode, "threshold": self.cfg.groups.threshold},
            "channels": channels,
            "sessions": len(self.hub.sessions),
            "attention": self.hub.mind.snapshot(),
            "interests": self.hub.agent.topics(),
            "errors": self.store.recent_errors(5, since=time.time() - 24 * 3600),
            "uptime": round(time.time() - self.created),
        }

    async def health(self):
        return {"status": "ok", "model": MODEL_ID, "time": time.time()}

    async def api_usage(self, days: float = 7):
        """Token totals per API/model that actually answered (fallbacks count under the backend used)."""
        from .llm.usage import estimate_usd
        since = time.time() - max(0.0, days) * 86400
        rows = self.store.usage_summary(since)
        for row in rows:
            row["usd"] = estimate_usd(row["model"], row["hit"], row["miss"], row["completion"])
        return {"since": since, "days": days, "providers": rows}

    async def models(self):
        return {"object": "list", "data": [{
            "id": MODEL_ID, "object": "model", "created": int(self.created),
            "owned_by": "twin", "name": "Twin",
        }]}

    async def open_webui(self, request: Request):
        """Old entry point (it used to sign in to Open WebUI): the console is served right here now."""
        return RedirectResponse("/#chats", status_code=303)

    # -- Twin config console ----------------------------------------------
    def _config_html(self, saved: bool = False, error: str = "", changed: str = "") -> str:
        """Standalone settings page generated from the same schema as /api/settings."""
        def esc(value) -> str:
            return html.escape(str(value))

        info = settings.describe(self.cfg)
        blocks = []
        for section in info["sections"]:
            rows = []
            for f in section["fields"]:
                name = f"{section['id']}.{f['key']}"
                value, label = f["value"], esc(f["label"]) + (" ↻" if f["restart"] else "")
                hint = f'<small>{esc(f["help"])}</small>' if f["help"] else ""
                if f["kind"] == "bool":
                    rows.append(f'<label class="check"><input type="hidden" name="{name}" value="off">'
                                f'<input type="checkbox" name="{name}"{" checked" if value else ""}> '
                                f'{label}</label>{hint}')
                elif f["kind"] in ("select", "model"):
                    labels = f.get("option_labels", {})
                    options = "".join(f'<option value="{esc(o)}"{" selected" if o == value else ""}>'
                                      f'{esc(labels.get(o, o))}</option>' for o in f["options"])
                    rows.append(f'<label class="field"><span>{label}</span>'
                                f'<select name="{name}">{options}</select>{hint}</label>')
                elif f["kind"] in {"text", "lines"}:
                    text = "\n".join(value) if f["kind"] == "lines" else value
                    size = 8 if f["kind"] == "text" else 4
                    rows.append(f'<label class="field"><span>{label}</span>'
                                f'<textarea name="{name}" rows="{size}">{esc(text)}</textarea>{hint}</label>')
                else:
                    kind = "number" if f["kind"] in {"int", "float"} else "text"
                    step = ' step="any"' if f["kind"] == "float" else ""
                    rows.append(f'<label class="field"><span>{label}</span>'
                                f'<input type="{kind}"{step} name="{name}" value="{esc(value)}">{hint}</label>')
            note = f'<p class="hint">{esc(section["help"])}</p>' if section["help"] else ""
            grid = ' class="grid"' if section["wide"] else ""
            blocks.append(f'<section{" class=wide" if section["wide"] else ""}><h2>{esc(section["title"])}</h2>'
                          f'<div{grid}>{"".join(rows)}</div>{note}</section>')
        if error:
            banner = f'<div class="banner err">保存失败：{esc(error)}</div>'
        elif saved:
            banner = '<div class="banner ok">已保存到 config.toml，并已应用到运行中的 Twin。' + (
                f' 需要重启 <code>twin api</code> 才生效：{esc(changed)}' if changed else "") + "</div>"
        else:
            banner = ""
        secret = info["secrets"]["llm"]
        return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Twin 配置</title>
<style>
:root {{ --bg:#fff; --card:#fff; --ink:#1f2328; --muted:#6b7280; --line:#e5e7eb; --accent:#111827; --rose:#b42318; }}
@media (prefers-color-scheme: dark) {{ :root {{ --bg:#171717; --card:#1f1f1f; --ink:#e5e5e5;
  --muted:#a3a3a3; --line:#333; --accent:#f5f5f5; --rose:#f97066; }} }}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--ink);
  font:14px/1.55 system-ui,"Noto Sans CJK SC","Source Han Sans SC",sans-serif; }}
header {{ display:flex; justify-content:space-between; align-items:center; gap:16px; padding:14px 22px;
  border-bottom:1px solid var(--line); }}
h1 {{ font-size:16px; margin:0; }} header p {{ margin:2px 0 0; color:var(--muted); font-size:12px; }}
form {{ max-width:1080px; margin:16px auto 48px; padding:0 16px; display:grid;
  grid-template-columns:1fr 1fr; gap:14px; }}
section {{ background:var(--card); border:1px solid var(--line); border-radius:14px; padding:14px 16px; }}
section.wide {{ grid-column:1 / -1; }}
.grid {{ display:grid; grid-template-columns:repeat(3,1fr); gap:0 12px; }}
h2 {{ font-size:13px; margin:0 0 6px; }}
.field {{ display:flex; flex-direction:column; gap:3px; margin:8px 0; }}
.field span {{ color:var(--muted); font-size:12px; }}
small {{ color:var(--muted); font-size:11.5px; }}
input, textarea, select {{ width:100%; border:1px solid var(--line); border-radius:9px; padding:7px 9px;
  background:transparent; color:var(--ink); font:inherit; }}
textarea {{ resize:vertical; }}
.check {{ display:flex; align-items:center; gap:7px; margin:10px 0 2px; font-size:13px; }}
.check input {{ width:auto; }}
.actions {{ grid-column:1 / -1; display:flex; align-items:center; gap:12px; }}
button {{ border:0; background:var(--accent); color:var(--bg); border-radius:10px; padding:9px 20px;
  font-weight:600; cursor:pointer; }}
.banner {{ grid-column:1 / -1; padding:9px 12px; border-radius:10px; font-size:12.5px; border:1px solid var(--line); }}
.banner.err {{ color:var(--rose); }}
.hint {{ color:var(--muted); font-size:12px; margin:6px 0 0; }}
@media (max-width:800px) {{ form {{ grid-template-columns:1fr; }} .grid {{ grid-template-columns:1fr 1fr; }} }}
</style></head><body>
<header><div><h1>Twin 配置</h1><p>保存会写入 config.toml（先备份）并立即应用；标 ↻ 的需要重启 twin api。</p></div>
<div class="hint">{'' if secret is None else ('模型密钥已配置' if secret else '模型密钥未配置（写入 .env）')}</div></header>
<form method="post" action="/config">
{banner}
{"".join(blocks)}
<div class="actions"><button type="submit">保存</button></div>
</form></body></html>"""

    async def config_page(self, request: Request):
        return HTMLResponse(self._config_html(saved=request.query_params.get("saved") == "1",
                                              changed=request.query_params.get("restart", "")))

    async def save_config(self, request: Request):
        form: dict[str, str] = {}
        for name, values in parse_qs((await request.body()).decode(), keep_blank_values=True).items():
            form[name] = values[-1]  # checkboxes post a hidden "off" first, then "on" when ticked
        updates: dict[str, dict] = {}
        for name, value in form.items():
            section, _, key = name.partition(".")
            if key:
                updates.setdefault(section, {})[key] = value
        try:
            result = self.update_settings(updates)
        except (ValueError, KeyError, OSError, tomllib.TOMLDecodeError) as error:
            return HTMLResponse(self._config_html(error=str(error)), status_code=400)
        query = "saved=1" + (f"&restart={','.join(result.restart)}" if result.restart else "")
        return RedirectResponse(f"/config?{query}", status_code=303)

    # -- request preparation ----------------------------------------------
    @staticmethod
    def _chat_id(body: dict, messages: list[dict], first_user: str) -> str:
        metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
        marker = metadata.get("chat_id") or body.get("chat_id") or body.get("user")
        seed = str(marker) if marker else first_user
        return "owui_" + hashlib.sha1(seed.encode()).hexdigest()[:16]

    def _seed(self, chat_id: str, history: list[dict], now: float):
        base = now - len(history) - 1
        for index, message in enumerate(history):
            role = message.get("role")
            if role not in {"user", "assistant"}:
                continue
            text = _text(message.get("content")).strip()
            if not text:
                continue
            outgoing = role == "assistant"
            msg_id = "seed_" + hashlib.sha1(
                f"{chat_id}:{index}:{role}:{text}".encode()).hexdigest()[:16]
            self.store.add(Message(
                "api", chat_id, msg_id, "owner" if outgoing else "peer",
                "我" if outgoing else "用户", text, ts=base + index,
                outgoing=outgoing, by_agent=outgoing, chat_title="Open WebUI"))

    async def _wait_turn(self, chat_id: str, baseline: str, timeout: float) -> str:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            turn_id = self.store.latest_trace_turn(("api", chat_id))
            if turn_id and turn_id != baseline:
                return turn_id
            await asyncio.sleep(0.04)
        return ""

    async def _stages(self, turn_id: str, timeout: float):
        seen = 0
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            stages = self.store.traces(turn_id)
            while seen < len(stages):
                stage = stages[seen]
                seen += 1
                yield stage
                if stage.get("stage") == "turn_end":
                    return
            await asyncio.sleep(0.06)

    def _reply(self, chat_id: str, since: float) -> list[str]:
        messages = self.store.recent(("api", chat_id), 40)
        return [message.text for message in messages
                if message.by_agent and message.text and message.ts >= since]

    # -- HTTP handlers -----------------------------------------------------
    async def chat(self, request: Request):
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return JSONResponse({"error": {"message": "invalid json"}}, status_code=400)
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            return JSONResponse({"error": {"message": "messages is required"}}, status_code=400)
        user_indexes = [i for i, message in enumerate(messages)
                        if isinstance(message, dict) and message.get("role") == "user"]
        if not user_indexes:
            return JSONResponse({"error": {"message": "a user message is required"}}, status_code=400)
        last_index = user_indexes[-1]
        last_text = _text(messages[last_index].get("content")).strip()
        if not last_text:
            return JSONResponse({"error": {"message": "empty user message"}}, status_code=400)
        if last_text.startswith("### Task:"):
            # Open WebUI's own background jobs (titles, tags, follow-ups): not someone talking to
            # the agent. Answer empty so the UI falls back, and keep them out of the main loop.
            return JSONResponse(self._completion(str(body.get("model") or MODEL_ID), "{}", "", "stop"))
        first_user = next((_text(message.get("content")).strip() for message in messages
                           if isinstance(message, dict) and message.get("role") == "user"), last_text)
        chat_id = self._chat_id(body, messages, first_user)
        now = time.time()
        self._seed(chat_id, messages[:last_index], now)
        baseline = self.store.latest_trace_turn(("api", chat_id))
        incoming = Message("api", chat_id, uuid4().hex, "peer", "用户", last_text,
                           ts=now, chat_title="Open WebUI")
        self.hub.receive(incoming)
        timeout = float(body.get("twin_timeout") or 75)
        turn_id = await self._wait_turn(chat_id, baseline, timeout)
        model = str(body.get("model") or MODEL_ID)
        if not turn_id:
            content = "（这一轮没有开始，检查 Twin 是否在运行或会话是否被接管）"
            return JSONResponse(self._completion(model, content, "", "length"))
        if body.get("stream"):
            return StreamingResponse(
                self._stream(model, chat_id, turn_id, now, timeout),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        reasoning = []
        async for stage in self._stages(turn_id, timeout):
            reasoning.append(format_stage(stage))
        content = "\n".join(self._reply(chat_id, now)) or "（这一轮选择保持沉默）"
        return JSONResponse(self._completion(model, content, "".join(reasoning), "stop"))

    def _completion(self, model: str, content: str, reasoning: str, finish: str) -> dict:
        message = {"role": "assistant", "content": content}
        if reasoning:
            message["reasoning_content"] = reasoning
        return {
            "id": f"chatcmpl-{uuid4().hex}", "object": "chat.completion",
            "created": int(time.time()), "model": model,
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }

    async def _stream(self, model: str, chat_id: str, turn_id: str,
                      since: float, timeout: float):
        completion_id = f"chatcmpl-{uuid4().hex}"
        created = int(time.time())

        def chunk(delta: dict, finish: str | None = None) -> str:
            return "data: " + json.dumps({
                "id": completion_id, "object": "chat.completion.chunk",
                "created": created, "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }, ensure_ascii=False) + "\n\n"

        yield chunk({"role": "assistant"})
        async for stage in self._stages(turn_id, timeout):
            text = format_stage(stage)
            if text:
                yield chunk({"reasoning_content": text})
        content = "\n".join(self._reply(chat_id, since)) or "（这一轮选择保持沉默）"
        yield chunk({"content": content})
        yield chunk({}, "stop")
        yield "data: [DONE]\n\n"


async def serve(cfg: Config, store: Store, hub: Hub, host: str = "127.0.0.1", port: int = 8766):
    app = Bridge(cfg, store, hub).app
    config = uvicorn.Config(app, host=host, port=port, log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    server.install_signal_handlers = False
    await server.serve()
