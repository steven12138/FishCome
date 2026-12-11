"""ChatGPT subscription models over HTTP, using the Codex CLI's own login.

`codex login` leaves OAuth tokens in ~/.codex/auth.json. This backend calls the same
endpoint the Codex CLI uses (chatgpt.com/backend-api/codex/responses, the Responses API),
the way opencode's codex-auth plugin and ChatMock do, so ordinary chat and tool-calling
turns run on the subscription instead of a paid API key, without spawning `codex exec`.

The endpoint is not a public API: it only accepts `store=false` + `stream=true`, ignores
token limits and sampling parameters, and can change without notice. Callers keep a
fallback (the FallbackLLM chain) for when it breaks.

Token refresh: the access token lasts days. When it is about to expire (or a call returns
401) we re-read auth.json first (the CLI may already have refreshed it), and only then
refresh ourselves and write the rotated tokens back, so the CLI stays logged in.
"""

from __future__ import annotations

import asyncio
import base64
import fcntl
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import httpx

from .base import LLMError

log = logging.getLogger(__name__)

URL = "https://chatgpt.com/backend-api/codex/responses"
TOKEN_URL = "https://auth.openai.com/oauth/token"
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"


def auth_path() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "auth.json"


def _claims(token: str) -> dict:
    try:
        part = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError):
        return {}


def _which_limit(headers) -> str:
    """Which window ran out, from the x-codex-* headers: "，5 小时窗口满了，21:30 重置"."""
    out = ""
    for key, name in (("primary", "5 小时窗口"), ("secondary", "每周额度")):
        try:
            used = float(headers.get(f"x-codex-{key}-used-percent") or 0)
            reset = float(headers.get(f"x-codex-{key}-reset-at") or 0)
        except ValueError:
            continue
        if used >= 100:
            when = time.strftime("%m-%d %H:%M" if reset - time.time() > 86400 else "%H:%M", time.localtime(reset))
            out += f"，{name}满了，{when} 重置" if reset else f"，{name}满了"
    return out


def available() -> bool:
    try:
        tokens = json.loads(auth_path().read_text()).get("tokens") or {}
    except (OSError, ValueError):
        return False
    return bool(tokens.get("access_token") and tokens.get("refresh_token"))


class CodexHTTP:
    """Same contract as OpenAICompatAPI: complete(), complete_with_images(), chat(messages, tools)."""

    def __init__(self, model: str = "", effort: str = "low", timeout: float = 90.0, verbosity: str = "low"):
        self.model = model or "gpt-5.6-luna"
        self.effort = effort if effort in ("none", "low", "medium", "high", "xhigh") else "low"
        self.timeout, self.verbosity = timeout, verbosity
        self.name = f"codex_http:{self.model}"
        self.session = uuid4().hex          # one cache key per process: the stable prefix is reused
        self.last_reasoning = ""
        self.last_usage: dict = {}
        self._lock = asyncio.Lock()

    # -- auth -------------------------------------------------------------------------------
    def _read(self) -> dict:
        try:
            return json.loads(auth_path().read_text())
        except (OSError, ValueError) as error:
            raise LLMError("Codex 还没登录（找不到 ~/.codex/auth.json），在终端运行 codex login") from error

    def _tokens(self) -> tuple[str, str]:
        tokens = self._read().get("tokens") or {}
        access = tokens.get("access_token") or ""
        account = tokens.get("account_id") or (_claims(access).get("https://api.openai.com/auth") or {}).get(
            "chatgpt_account_id", "")
        if not access or not account:
            raise LLMError("Codex 登录信息不完整，在终端重新运行 codex login")
        return access, account

    async def _fresh_tokens(self, force: bool = False) -> tuple[str, str]:
        access, account = self._tokens()
        if not force and _claims(access).get("exp", 0) - time.time() > 600:
            return access, account
        async with self._lock:
            return await asyncio.to_thread(self._refresh, access)

    def _refresh(self, stale: str) -> tuple[str, str]:
        path = auth_path()
        with open(path.with_suffix(".twin-lock"), "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._read()
            tokens = data.get("tokens") or {}
            if tokens.get("access_token") and tokens["access_token"] != stale \
                    and _claims(tokens["access_token"]).get("exp", 0) - time.time() > 600:
                return self._tokens()       # the CLI (or another process) refreshed it already
            r = httpx.post(TOKEN_URL, timeout=30, data={
                "grant_type": "refresh_token", "refresh_token": tokens.get("refresh_token", ""),
                "client_id": CLIENT_ID})
            if r.status_code >= 400:
                raise LLMError(f"Codex 令牌刷新失败 {r.status_code}；在终端重新运行 codex login")
            fresh = r.json()
            tokens["access_token"] = fresh["access_token"]
            tokens["refresh_token"] = fresh.get("refresh_token") or tokens.get("refresh_token")
            if fresh.get("id_token"):
                tokens["id_token"] = fresh["id_token"]
            data["tokens"] = tokens
            data["last_refresh"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            tmp = path.with_suffix(".twin-tmp")
            tmp.write_text(json.dumps(data, indent=2))
            os.chmod(tmp, 0o600)
            owner = path.stat()
            if os.geteuid() == 0 and (owner.st_uid, owner.st_gid) != (0, 0):
                # A container sharing the host's ~/.codex as root: keep the file the host user's,
                # or their own codex could no longer read it.
                os.chown(tmp, owner.st_uid, owner.st_gid)
            tmp.replace(path)
            log.info("codex_http: refreshed ChatGPT token")
            return self._tokens()

    # -- request translation -----------------------------------------------------------------
    @staticmethod
    def _content(content, role: str) -> list[dict]:
        kind = "output_text" if role == "assistant" else "input_text"
        if isinstance(content, str):
            return [{"type": kind, "text": content}] if content else []
        parts = []
        for part in content or []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                parts.append({"type": kind, "text": part.get("text") or ""})
            elif part.get("type") == "image_url" and role != "assistant":
                url = (part.get("image_url") or {}).get("url") or ""
                if url:
                    parts.append({"type": "input_image", "image_url": url})
        return parts

    def _translate(self, messages: list[dict]) -> tuple[str, list[dict]]:
        """Chat Completions messages -> (instructions, Responses input items)."""
        instructions, items = [], []
        for m in messages:
            role = m.get("role")
            if role == "system":
                text = m.get("content") if isinstance(m.get("content"), str) else " ".join(
                    p.get("text", "") for p in m.get("content") or [] if isinstance(p, dict))
                if not items:
                    instructions.append(text)       # the stable head: Codex caches it
                else:
                    items.append({"type": "message", "role": "developer",
                                  "content": [{"type": "input_text", "text": text}]})
            elif role in ("user", "assistant"):
                parts = self._content(m.get("content"), role)
                if parts:
                    items.append({"type": "message", "role": role, "content": parts})
                for call in m.get("tool_calls") or []:
                    fn = call.get("function") or {}
                    items.append({"type": "function_call", "call_id": call.get("id") or uuid4().hex,
                                  "name": fn.get("name", ""), "arguments": fn.get("arguments") or "{}"})
            elif role == "tool":
                out = m.get("content")
                items.append({"type": "function_call_output", "call_id": m.get("tool_call_id", ""),
                              "output": out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)})
        # A tool output whose call is missing would be rejected: keep it as plain context.
        calls = {i["call_id"] for i in items if i["type"] == "function_call"}
        items = [i if i["type"] != "function_call_output" or i["call_id"] in calls else
                 {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"[工具结果] {i['output']}"}]}
                 for i in items]
        return "\n\n".join(x for x in instructions if x), items

    @staticmethod
    def _tools(tools: list[dict] | None) -> list[dict]:
        out = []
        for t in tools or []:
            fn = t.get("function") if t.get("type") == "function" else None
            if fn:
                out.append({"type": "function", "name": fn["name"], "description": fn.get("description", ""),
                            "parameters": fn.get("parameters") or {"type": "object", "properties": {}}})
        return out

    # -- calls --------------------------------------------------------------------------------
    async def _call(self, instructions: str, items: list[dict], tools: list[dict]) -> dict:
        try:
            return await self._post(instructions, items, tools)
        except httpx.HTTPError as error:      # network trouble must reach the fallback chain
            raise LLMError(f"codex_http 网络错误：{type(error).__name__}: {error}"[:300]) from error

    async def _post(self, instructions: str, items: list[dict], tools: list[dict]) -> dict:
        body = {"model": self.model, "instructions": instructions or "You are a helpful assistant.",
                "input": items, "store": False, "stream": True,
                "reasoning": {"effort": self.effort, "summary": "auto"},
                "text": {"verbosity": self.verbosity},
                "include": ["reasoning.encrypted_content"], "prompt_cache_key": self.session}
        if tools:
            body.update(tools=tools, tool_choice="auto", parallel_tool_calls=True)
        for attempt in range(2):
            access, account = await self._fresh_tokens(force=bool(attempt))
            headers = {"Authorization": f"Bearer {access}", "chatgpt-account-id": account,
                       "OpenAI-Beta": "responses=experimental", "originator": "codex_cli_rs",
                       "session_id": self.session, "accept": "text/event-stream",
                       "content-type": "application/json"}
            async with httpx.AsyncClient(timeout=self.timeout) as http:
                async with http.stream("POST", URL, json=body, headers=headers) as r:
                    if r.status_code == 401 and not attempt:
                        continue
                    if r.status_code >= 400:
                        text = (await r.aread()).decode("utf-8", "replace")[:400]
                        if r.status_code in (404, 429) and "usage" in text.lower():
                            raise LLMError(f"ChatGPT 订阅额度用完了（{r.status_code}{_which_limit(r.headers)}）")
                        raise LLMError(f"codex_http {r.status_code}: {text}")
                    return await self._read_stream(r)
        raise LLMError("codex_http: 登录失效（401），在终端重新运行 codex login")

    async def _read_stream(self, r) -> dict:
        text, reasoning, calls, final = [], [], [], None
        async for line in r.aiter_lines():
            if not line.startswith("data:"):
                continue
            try:
                event = json.loads(line[5:].strip())
            except ValueError:
                continue
            kind = event.get("type", "")
            if kind == "response.output_text.delta":
                text.append(event.get("delta") or "")
            elif kind == "response.reasoning_summary_text.delta":
                reasoning.append(event.get("delta") or "")
            elif kind == "response.output_item.done":
                item = event.get("item") or {}
                if item.get("type") == "function_call":
                    calls.append(item)
            elif kind in ("response.completed", "response.done"):
                final = event.get("response") or {}
                break
            elif kind in ("response.failed", "error"):
                detail = (event.get("response") or {}).get("error") or event.get("error") or event
                raise LLMError(f"codex_http failed: {str(detail)[:300]}")
        if final is None and not text and not calls:
            raise LLMError("codex_http: 流提前结束，没有拿到回复")
        usage = (final or {}).get("usage") or {}
        cached = (usage.get("input_tokens_details") or {}).get("cached_tokens")
        self.last_usage = {"prompt_tokens": usage.get("input_tokens"),
                           "completion_tokens": usage.get("output_tokens"),
                           "cache_hit_tokens": cached,
                           "cache_miss_tokens": (usage.get("input_tokens") or 0) - (cached or 0) if usage else None}
        self.last_reasoning = "".join(reasoning)
        if not text and not calls and final:
            # Some events only arrive in the final object.
            for item in final.get("output") or []:
                if item.get("type") == "message":
                    text += [c.get("text", "") for c in item.get("content") or [] if c.get("type") == "output_text"]
                elif item.get("type") == "function_call":
                    calls.append(item)
        message: dict = {"role": "assistant", "content": "".join(text)}
        if calls:
            message["tool_calls"] = [{"id": c.get("call_id") or c.get("id") or uuid4().hex, "type": "function",
                                      "function": {"name": c.get("name", ""), "arguments": c.get("arguments") or "{}"}}
                                     for c in calls]
        if self.last_reasoning:
            message["reasoning_content"] = self.last_reasoning
        if (final or {}).get("status") == "incomplete":
            # Cut off (output token cap, content filter): tool arguments may be cut short too.
            reason = ((final or {}).get("incomplete_details") or {}).get("reason") or "incomplete"
            message["stop"] = "length" if reason == "max_output_tokens" else str(reason)
        return message

    def supports_tools(self) -> bool:
        return True

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        self.last_reasoning, self.last_usage = "", {}
        instructions, items = self._translate(messages)
        return await self._call(instructions, items, self._tools(tools))

    async def complete(self, system: str, prompt: str) -> str:
        message = await self.chat([{"role": "system", "content": system}, {"role": "user", "content": prompt}])
        return message.get("content") or ""

    async def complete_with_images(self, system: str, prompt: str, images: list[tuple[str, Path]]) -> str:
        from ..vision import image_block
        parts: list[dict] = [{"type": "text", "text": prompt}]
        for label, path in images:
            try:
                block = await asyncio.to_thread(image_block, path)
            except (OSError, ValueError):
                continue
            parts += [{"type": "text", "text": label}, block]
        message = await self.chat([{"role": "system", "content": system}, {"role": "user", "content": parts}])
        return message.get("content") or ""


async def generate_image(model: str, prompt: str, reference: Path | None = None, timeout: float = 150.0) -> bytes:
    """One picture through the built-in image_generation tool (same subscription, no CLI process).
    Returns PNG bytes."""
    llm = CodexHTTP(model, "low", timeout)
    parts: list[dict] = [{"type": "input_text", "text": prompt}]
    if reference is not None and reference.is_file():
        from ..vision import image_block
        block = await asyncio.to_thread(image_block, reference)
        parts.append({"type": "input_image", "image_url": block["image_url"]["url"]})
    body = {"model": llm.model, "instructions": "你是画图助手：调用 image_generation 画一张图，不要输出其他内容。",
            "input": [{"type": "message", "role": "user", "content": parts}],
            "tools": [{"type": "image_generation", "output_format": "png"}],
            "tool_choice": "auto", "store": False, "stream": True,
            "reasoning": {"effort": "low", "summary": "auto"}, "include": ["reasoning.encrypted_content"]}
    for attempt in range(2):
        access, account = await llm._fresh_tokens(force=bool(attempt))
        headers = {"Authorization": f"Bearer {access}", "chatgpt-account-id": account,
                   "OpenAI-Beta": "responses=experimental", "originator": "codex_cli_rs",
                   "session_id": llm.session, "accept": "text/event-stream"}
        try:
            async with httpx.AsyncClient(timeout=timeout) as http:
                async with http.stream("POST", URL, json=body, headers=headers) as r:
                    if r.status_code == 401 and not attempt:
                        continue
                    if r.status_code >= 400:
                        raise LLMError(f"codex_http 画图 {r.status_code}: "
                                       f"{(await r.aread()).decode('utf-8', 'replace')[:300]}")
                    async for line in r.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        try:
                            event = json.loads(line[5:].strip())
                        except ValueError:
                            continue
                        kind = event.get("type", "")
                        item = event.get("item") or {}
                        if kind == "response.output_item.done" and item.get("type") == "image_generation_call" \
                                and item.get("result"):
                            return base64.b64decode(item["result"])
                        if kind in ("response.failed", "error"):
                            raise LLMError(f"codex_http 画图失败：{str(event)[:300]}")
                        if kind in ("response.completed", "response.done"):
                            for out in (event.get("response") or {}).get("output") or []:
                                if out.get("type") == "image_generation_call" and out.get("result"):
                                    return base64.b64decode(out["result"])
                            raise LLMError("codex_http：模型没有调用画图")
        except httpx.HTTPError as error:
            raise LLMError(f"codex_http 画图网络错误：{type(error).__name__}") from error
    raise LLMError("codex_http 画图：登录失效")
