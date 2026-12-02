from __future__ import annotations

import json

from ..config import Config
from .base import LLM, LLMError


class EchoLLM:
    """Offline stand-in: replies with a short acknowledgement of the last line."""

    name = "echo"

    async def complete(self, system: str, prompt: str) -> str:
        scene = json.loads(prompt)
        if "chats" in scene:
            return json.dumps({"index": 0})
        if scene.get("reflect"):
            return ""
        if "tools" in scene:
            return json.dumps({"tool": "finish", "quote": ""})
        msg = scene["incoming"][-1]
        text = msg["text"].strip()
        if "followup" in scene:
            if text in {"嗯", "好的", "收到"}:
                action = "listen"
            elif text.endswith(("…", "...")) and not scene["followup"]:
                action = "wait"
            else:
                action = "ack"
            if scene.get("group_turn"):
                return json.dumps({"action": action, "focus": msg["id"], "audience": "unclear"})
            return json.dumps({"options": [{"action": action, "focus": msg["id"], "strength": 4}]})
        return f"收到「{text[:20]}」"


def build_llm(cfg: Config) -> LLM:
    """The configured backend, wrapped with `[llm] fallback` backends if any."""
    primary = _backend(cfg, cfg.llm.backend, cfg.llm.selected_model, cfg.llm.selected_effort)
    chain = [primary]
    for entry in cfg.llm.fallback:
        # "codex_cli" or "codex_cli:gpt-5.6-luna" (backend, optional model)
        name, _, model = str(entry).partition(":")
        if name and not (name == cfg.llm.backend and model in ("", cfg.llm.selected_model)):
            chain.append(_backend(cfg, name.strip(), model.strip(), "low"))
    if len(chain) == 1:
        return primary
    from .fallback import FallbackLLM
    return FallbackLLM(chain)


def provider_names(cfg: Config) -> list[str]:
    return [str(p["name"]) for p in getattr(cfg.llm, "providers", None) or [] if isinstance(p, dict) and p.get("name")]


def provider(cfg: Config, name: str) -> dict | None:
    return next((p for p in getattr(cfg.llm, "providers", None) or []
                 if isinstance(p, dict) and p.get("name") == name), None)


def _backend(cfg: Config, backend: str, model: str, effort: str) -> LLM:
    c = cfg.llm
    if ":" in backend:                 # "service:model" (a role set from the console)
        backend, _, embedded = backend.partition(":")
        model = embedded or model
    if (service := provider(cfg, backend)) is not None:
        from .api_backends import OpenAICompatAPI
        model = model or next(iter(service.get("models") or []), "")
        key = service.get("api_key") or (cfg.secret(service["api_key_env"]) if service.get("api_key_env") else None)
        # No reasoning_effort: not every compatible server accepts it.
        llm = OpenAICompatAPI(str(service.get("base_url") or "").rstrip("/"), key, model, c.max_tokens, c.timeout, "")
        llm.name = f"{backend}:{model}"
        return llm
    workdir = cfg.data_dir / "llm-workdir"
    match backend:
        case "claude_cli":
            from .cli_backends import ClaudeCLI
            return ClaudeCLI(workdir, model, effort, c.timeout)
        case "codex_cli" | "codex_oauth":
            from .cli_backends import CodexCLI
            return CodexCLI(workdir, model, effort, c.timeout, oauth=backend == "codex_oauth")
        case "codex_http":
            from .codex_http import CodexHTTP
            return CodexHTTP(model or c.codex_model or c.model, effort if effort != "none" else "low",
                             min(c.timeout, 90.0) if c.timeout else 90.0)
        case "anthropic":
            from .api_backends import AnthropicAPI
            return AnthropicAPI(model, effort, c.max_tokens, cfg.secret("ANTHROPIC_API_KEY"))
        case "deepseek":
            from .api_backends import OpenAICompatAPI
            llm = OpenAICompatAPI("https://api.deepseek.com", cfg.secret("DEEPSEEK_API_KEY"),
                                  model or "deepseek-flash", c.max_tokens, c.timeout, "none")
            llm.name = f"deepseek:{model or 'deepseek-flash'}"   # usage is reported per API, not transport
            return llm
        case "openai_compat":
            from .api_backends import OpenAICompatAPI
            return OpenAICompatAPI(c.base_url, cfg.secret(c.api_key_env), model, c.max_tokens, c.timeout, effort)
        case "echo":
            return EchoLLM()
    raise LLMError(f"unknown llm.backend {backend!r}")


__all__ = ["LLM", "LLMError", "build_llm", "EchoLLM"]
