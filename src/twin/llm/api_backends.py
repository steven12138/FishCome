"""HTTP API backends: Anthropic (official SDK) and any OpenAI-compatible endpoint."""

from __future__ import annotations

from pathlib import Path

import httpx

from .base import LLMError


class AnthropicAPI:
    """Claude via the official SDK.

    Credentials resolve the SDK's usual way (ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN,
    or an `ant auth login` profile). Server-side refusal fallback is enabled.
    """

    def __init__(self, model: str = "", effort: str = "low", max_tokens: int = 2048, api_key: str | None = None):
        import anthropic

        self._anthropic = anthropic
        self.client = anthropic.AsyncAnthropic(api_key=api_key) if api_key else anthropic.AsyncAnthropic()
        self.model = model or "claude-opus-5-5"
        self.effort = effort
        self.max_tokens = max_tokens
        self.name = f"anthropic:{self.model}"
        self.last_reasoning = ""

    async def complete(self, system: str, prompt: str) -> str:
        a = self._anthropic
        self.last_reasoning = ""
        try:
            resp = await self.client.beta.messages.create(
                model=self.model,
                max_tokens=self.max_tokens,
                system=system,
                messages=[{"role": "user", "content": prompt}],
                output_config={"effort": self.effort},
                cache_control={"type": "ephemeral"},
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except a.RateLimitError as e:
            raise LLMError(f"rate limited: {e.message}") from e
        except a.APIStatusError as e:
            raise LLMError(f"Anthropic API error {e.status_code}: {e.message}") from e
        except a.APIConnectionError as e:
            raise LLMError(f"network error: {e}") from e
        if resp.stop_reason == "refusal":
            return "[skip]"
        self.last_reasoning = "".join(
            getattr(block, "thinking", "") for block in resp.content
            if getattr(block, "type", "") == "thinking")
        return "".join(b.text for b in resp.content if b.type == "text")


class OpenAICompatAPI:
    """Any `/chat/completions` endpoint (OpenAI GPT, DeepSeek, OpenRouter, local servers)."""

    def __init__(self, base_url: str, api_key: str | None, model: str, max_tokens: int = 2048,
                 timeout: float = 120.0, effort: str = ""):
        if not base_url or not model:
            raise LLMError("openai_compat needs llm.base_url and llm.model in config.toml")
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.model, self.max_tokens, self.timeout, self.effort = model, max_tokens, timeout, effort
        self.name = f"openai_compat:{model}"
        self.last_reasoning = ""
        self.last_usage: dict = {}

    async def complete(self, system: str, prompt: str) -> str:
        return await self._complete(system, prompt)

    async def complete_with_images(self, system: str, prompt: str, images: list[tuple[str, Path]]) -> str:
        from ..vision import image_block

        content = [{"type": "text", "text": prompt}]
        for label, image in images:
            content.extend([{"type": "text", "text": label}, image_block(image)])
        return await self._complete(system, content)

    async def _complete(self, system: str, content: str | list[dict]) -> str:
        message = await self.chat([{"role": "system", "content": system}, {"role": "user", "content": content}])
        return message.get("content") or ""

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        """One assistant step with native function calling; returns the assistant message dict."""
        self.last_reasoning = ""
        self.last_usage = {}
        body = {"model": self.model, "max_tokens": self.max_tokens, "messages": messages}
        if tools:
            body["tools"] = tools
        if self.effort:
            body["reasoning_effort"] = self.effort
        async with httpx.AsyncClient(timeout=self.timeout) as http:
            r = await http.post(self.url, json=body, headers=self.headers)
        if r.status_code >= 400:
            detail = "" if any(isinstance(m.get("content"), list) for m in messages) else f": {r.text[:300]}"
            raise LLMError(f"{self.url} -> {r.status_code}{detail}")
        data = r.json()
        try:
            message = data["choices"][0]["message"]
        except (KeyError, IndexError) as e:
            raise LLMError(f"unexpected response: {str(data)[:300]}") from e
        # DeepSeek's automatic prefix cache reports its effect here (absent on other endpoints).
        usage = data.get("usage") or {}
        self.last_usage = {"prompt_tokens": usage.get("prompt_tokens"),
                           "completion_tokens": usage.get("completion_tokens"),
                           "cache_hit_tokens": usage.get("prompt_cache_hit_tokens"),
                           "cache_miss_tokens": usage.get("prompt_cache_miss_tokens")}
        self.last_reasoning = message.get("reasoning_content") or ""
        if data["choices"][0].get("finish_reason") == "length":
            message = {**message, "stop": "length"}   # cut off by max_tokens: tool arguments may be too
        return message
