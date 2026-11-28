"""Try LLM backends in order; skip a backend for a while after a hard failure.

`[llm] fallback = ["claude_cli"]` keeps the agent answering when the primary
backend runs out of balance, loses its key, times out or rate-limits. Billing
and auth failures (402/401/403, "insufficient balance") open a circuit for
`cooldown` seconds so later turns go straight to the next backend instead of
paying the failing round trip every time.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path

from .base import LLM, LLMError

log = logging.getLogger(__name__)
HARD = re.compile(r"\b(?:401|402|403)\b|insufficient[ _]balance|invalid api key|unauthori[sz]ed|"
                  r"not logged in|quota|usage limit|rate limit", re.I)


class FallbackLLM:
    def __init__(self, backends: list[LLM], cooldown: float = 600.0):
        if not backends:
            raise ValueError("FallbackLLM needs at least one backend")
        self.backends = backends
        self.cooldown = cooldown
        self.open_until: dict[int, float] = {}
        self.name = backends[0].name
        self.last_used = self.name
        self.last_reasoning = ""
        self.last_usage: dict = {}
        self.last_errors: list[str] = []

    async def complete(self, system: str, prompt: str) -> str:
        return await self._complete(system, prompt, [], start=0)

    async def _complete(self, system: str, prompt: str, errors: list[str], *, start: int) -> str:
        now = time.monotonic()
        candidates = range(start, len(self.backends))
        order = [i for i in candidates if self.open_until.get(i, 0) <= now]
        # Every circuit open: still try them all rather than fail without trying.
        for i in order or candidates:
            backend = self.backends[i]
            try:
                text = await backend.complete(system, prompt)
            except (LLMError, TimeoutError, asyncio.TimeoutError, OSError) as error:
                message = f"{backend.name}: {type(error).__name__}: {error}"[:400]
                errors.append(message)
                if HARD.search(str(error)):
                    self.open_until[i] = time.monotonic() + self.cooldown
                log.warning("LLM backend failed, trying next: %s", message)
                continue
            self.open_until.pop(i, None)
            self.last_used = backend.name
            self.last_reasoning = getattr(backend, "last_reasoning", "") or ""
            self.last_usage = getattr(backend, "last_usage", {}) or {}
            self.last_errors = errors
            return text
        self.last_errors = errors
        raise LLMError(" | ".join(errors) or "no LLM backend available")

    async def complete_with_images(self, system: str, prompt: str, images: list[tuple[str, Path]]) -> str:
        """Only the selected provider gets the original images; fallbacks see text."""
        primary = self.backends[0]
        see = getattr(primary, "complete_with_images", None)
        if see is None or self.open_until.get(0, 0) > time.monotonic():
            return await self.complete(system, prompt)
        try:
            text = await see(system, prompt, images)
        except (LLMError, TimeoutError, OSError) as error:
            message = f"{primary.name}: {type(error).__name__}: {error}"[:400]
            if HARD.search(str(error)):
                self.open_until[0] = time.monotonic() + self.cooldown
            log.warning("LLM image backend failed, trying text fallback: %s", message)
            return await self._complete(system, prompt, [message], start=1)
        self.last_used, self.last_errors = primary.name, []
        self.last_reasoning = getattr(primary, "last_reasoning", "") or ""
        self.last_usage = getattr(primary, "last_usage", {}) or {}
        return text

    def supports_tools(self) -> bool:
        return any(hasattr(b, "chat") for b in self.backends)

    async def chat(self, messages: list[dict], tools: list[dict] | None = None) -> dict:
        """Native tool calling on the first healthy backend that has it."""
        errors: list[str] = []
        now = time.monotonic()
        for i, backend in enumerate(self.backends):
            if not hasattr(backend, "chat") or self.open_until.get(i, 0) > now:
                continue
            try:
                message = await backend.chat(messages, tools)
            except (LLMError, TimeoutError, asyncio.TimeoutError, OSError) as error:
                errors.append(f"{backend.name}: {error}"[:300])
                if HARD.search(str(error)):
                    self.open_until[i] = time.monotonic() + self.cooldown
                continue
            self.last_used = backend.name
            self.last_reasoning = getattr(backend, "last_reasoning", "") or ""
            self.last_usage = getattr(backend, "last_usage", {}) or {}
            return message
        raise LLMError(" | ".join(errors) or "no backend with tool calling available")
