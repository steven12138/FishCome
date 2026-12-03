"""Try LLM backends in order; skip a backend for a while after a hard failure.

`[llm] fallback = ["claude_cli"]` keeps the agent answering when the primary
backend runs out of balance, loses its key, times out or rate-limits. Billing
and auth failures (402/401/403, "insufficient balance") open a circuit for
`cooldown` seconds so later turns go straight to the next backend instead of
paying the failing round trip every time.
"""

from __future__ import annotations

import logging
import re
import time
from pathlib import Path

import httpx

from .base import LLM, LLMError

log = logging.getLogger(__name__)
HARD = re.compile(r"\b(?:401|402|403)\b|insufficient[ _]balance|invalid api key|unauthori[sz]ed|"
                  r"not logged in|quota|usage limit|rate limit|额度", re.I)
BACKEND_ERRORS = (LLMError, TimeoutError, OSError, httpx.TransportError)


class FallbackLLM:
    def __init__(self, backends: list[LLM], cooldown: float = 600.0):
        if not backends:
            raise ValueError("FallbackLLM needs at least one backend")
        self.backends = backends
        self.cooldown = cooldown
        self.open_until: dict[int, float] = {}
        self.failed: dict[int, tuple[float, str]] = {}    # last error per backend (wall clock, message)
        self.answered: dict[int, float] = {}              # last success per backend (wall clock)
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
            except BACKEND_ERRORS as error:
                message = f"{backend.name}: {type(error).__name__}: {error}"[:400]
                errors.append(message)
                self._failed(i, error)
                continue
            self._answered(i)
            self.last_used = backend.name
            self.last_reasoning = getattr(backend, "last_reasoning", "") or ""
            self.last_usage = getattr(backend, "last_usage", {}) or {}
            self.last_errors = errors
            return text
        self.last_errors = errors
        raise LLMError(" | ".join(errors) or "no LLM backend available")

    async def complete_with_images(self, system: str, prompt: str, images: list[tuple[str, Path]]) -> str:
        """The images go to whichever backend answers, if it can look at them (DeepSeek can too);
        one that can't gets the text. A backend whose image call fails for another reason than
        quota or auth gets one text-only try before the next backend."""
        errors: list[str] = []
        now = time.monotonic()
        candidates = range(len(self.backends))
        order = [i for i in candidates if self.open_until.get(i, 0) <= now]
        for i in order or candidates:
            backend = self.backends[i]
            see = getattr(backend, "complete_with_images", None)
            try:
                if see is None:
                    text = await backend.complete(system, prompt)
                else:
                    try:
                        text = await see(system, prompt, images)
                    except BACKEND_ERRORS as error:
                        if HARD.search(str(error)):
                            raise
                        log.info("LLM %s could not take the images (%s), trying text", backend.name,
                                 f"{type(error).__name__}: {error}"[:160])
                        text = await backend.complete(system, prompt)
            except BACKEND_ERRORS as error:
                errors.append(f"{backend.name}: {type(error).__name__}: {error}"[:400])
                self._failed(i, error)
                continue
            self._answered(i)
            self.last_used = backend.name
            self.last_reasoning = getattr(backend, "last_reasoning", "") or ""
            self.last_usage = getattr(backend, "last_usage", {}) or {}
            self.last_errors = errors
            return text
        self.last_errors = errors
        raise LLMError(" | ".join(errors) or "no LLM backend available")

    def _failed(self, i: int, error: BaseException):
        """One log line when a backend starts being skipped, not one per call: with the quota gone,
        every chain (main loop, writer, background) used to warn on every single request."""
        now = time.monotonic()
        name = self.backends[i].name
        message = f"{type(error).__name__}: {error}"[:300]
        before = self.failed.get(i, (0.0, ""))
        self.failed[i] = (time.time(), message)
        if HARD.search(str(error)):          # out of balance / quota, bad key: skip it for a while
            was_open = self.open_until.get(i, 0) > now
            self.open_until[i] = now + self.cooldown
            if not was_open and self.answered.get(i, 0) >= before[0]:
                log.warning("LLM %s 用不了（%s），接下来 %d 分钟先用后面的模型", name, message[:160],
                            round(self.cooldown / 60))
            else:
                log.debug("LLM %s still failing: %s", name, message)
        elif before[1] != message or time.time() - before[0] > 60:
            log.warning("LLM %s 这次失败了，换下一个：%s", name, message[:200])

    def _answered(self, i: int):
        name = self.backends[i].name
        if self.failed.get(i, (0.0, ""))[0] > self.answered.get(i, 0.0):
            log.info("LLM %s 恢复了", name)
        self.open_until.pop(i, None)
        self.answered[i] = time.time()

    def state(self) -> list[dict]:
        """What the console shows next to each model: cooling down, last error, last answer."""
        now, mono = time.time(), time.monotonic()
        out = []
        for i, backend in enumerate(self.backends):
            failed_at, error = self.failed.get(i, (0.0, ""))
            answered_at = self.answered.get(i, 0.0)
            out.append({"name": backend.name, "cooling": max(0, round(self.open_until.get(i, 0) - mono)),
                        "error": error if failed_at > answered_at else "",
                        "error_ago": round(now - failed_at) if failed_at > answered_at else None,
                        "ok_ago": round(now - answered_at) if answered_at else None,
                        "last": backend.name == self.last_used and bool(answered_at)})
        return out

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
            except BACKEND_ERRORS as error:
                errors.append(f"{backend.name}: {error}"[:300])
                self._failed(i, error)
                continue
            self._answered(i)
            self.last_used = backend.name
            self.last_reasoning = getattr(backend, "last_reasoning", "") or ""
            self.last_usage = getattr(backend, "last_usage", {}) or {}
            self.last_errors = errors
            return message
        self.last_errors = errors
        raise LLMError(" | ".join(errors) or "no backend with tool calling available")
