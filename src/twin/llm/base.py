from __future__ import annotations

from typing import Protocol


class LLMError(RuntimeError):
    pass


class LLM(Protocol):
    """Provider-agnostic text completion.

    The agent never relies on tool calling: the reply protocol is plain text
    (one line per chat bubble, `[skip]` for silence), so CLI-driven
    subscription backends and raw APIs are interchangeable.
    """

    name: str

    async def complete(self, system: str, prompt: str) -> str: ...
