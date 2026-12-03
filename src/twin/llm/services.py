"""Model services as one list: the built-in ones (DeepSeek, the ChatGPT subscription over HTTP, Codex
CLI, Claude Code CLI) next to the OpenAI-compatible ones the owner adds in the console.

Every role (main loop, writer, background, fallback) is "service:model"; a bare built-in name is
read the old way (`explicit`). Built-ins keep their own transport in `llm._backend`. What the owner
can change about them (DeepSeek's key, each one's model list) is kept in `[llm] services`; custom
services stay in `[llm] providers`.
"""

from __future__ import annotations

import shutil

BUILTIN: dict[str, dict] = {
    "deepseek": {
        "label": "DeepSeek", "kind": "api", "base_url": "https://api.deepseek.com", "key_env": "DEEPSEEK_API_KEY",
        "hint": "按量付费。密钥在 platform.deepseek.com 创建；也是别的服务出错时的默认后备。",
    },
    "codex_http": {
        "label": "ChatGPT 订阅（HTTP 直连）", "kind": "login",
        "hint": "用 Codex 的 ChatGPT 登录，不额外花钱，画图也靠它。本机终端跑 codex login；Docker 里共享本机的登录：TWIN_CODEX_HOME=$HOME/.codex docker compose up -d。",
    },
    "codex_cli": {
        "label": "Codex CLI", "kind": "cli", "binary": "codex",
        "hint": "每次调用起一个 codex exec，比 HTTP 慢，适合后台。模型留空 = CLI 的默认模型。",
    },
    "claude_cli": {
        "label": "Claude Code CLI", "kind": "cli", "binary": "claude",
        "hint": "每次调用起一个 claude -p，适合后台。模型留空 = CLI 的默认模型。",
    },
}
DEFAULT_CODEX = "gpt-5.6-luna"


def saved(cfg, name: str) -> dict:
    value = (getattr(cfg.llm, "services", None) or {}).get(name)
    return value if isinstance(value, dict) else {}


def custom(cfg) -> list[dict]:
    return [p for p in getattr(cfg.llm, "providers", None) or [] if isinstance(p, dict) and p.get("name")]


def models(cfg, name: str) -> list[str]:
    """The models offered for a service. Built-ins without a saved list start from the old fields."""
    if name in BUILTIN:
        listed = saved(cfg, name).get("models")
        if isinstance(listed, list) and listed:
            return [str(m).strip() for m in listed]
        llm = cfg.llm
        if name == "deepseek":
            return [llm.deepseek_model or "deepseek-flash"]
        if name == "codex_http":
            return list(dict.fromkeys(m for m in (llm.focus_model, llm.model, DEFAULT_CODEX) if m))
        return [""]                       # CLIs: their own default model
    service = next((p for p in custom(cfg) if p["name"] == name), {})
    return [str(m) for m in service.get("models") or [] if m]


def key_source(cfg, name: str) -> str:
    """"env" (.env or the environment, which wins), "console" (saved here) or ""."""
    env = BUILTIN.get(name, {}).get("key_env")
    if not env:
        return ""
    import os
    if os.environ.get(env) or cfg.env.get(env):
        return "env"
    return "console" if saved(cfg, name).get("api_key") else ""


def status(cfg, name: str) -> tuple[bool, str]:
    """Can this service answer right now, and if not, why (shown next to it in the console)."""
    spec = BUILTIN.get(name)
    if spec is None:
        service = next((p for p in custom(cfg) if p["name"] == name), None)
        if service is None:
            return False, "没有这个服务"
        return (True, "") if service.get("base_url") else (False, "没填地址")
    if spec["kind"] == "api":
        return (True, "") if cfg.secret(spec["key_env"]) else (False, "没填密钥")
    if spec["kind"] == "login":
        from . import codex_http
        return (True, "") if codex_http.available() else (False, "Codex 没登录（找不到 ~/.codex/auth.json）")
    return (True, "") if shutil.which(spec["binary"]) else (False, f"这台机器上没有 {spec['binary']} 命令")


def explicit(cfg, value: str, role: str = "focus") -> str:
    """A role's value as "service:model". Old configs say just "deepseek" / "codex_http" and keep the
    model in separate fields, and each role read those fields its own way (llm._backend,
    focus._flash): translate exactly as the runtime does, so nothing changes by being shown."""
    value = str(value or "")
    if not value or ":" in value:
        return value
    llm = cfg.llm
    if value == "deepseek":
        model = "deepseek-flash" if role == "fallback" else (llm.deepseek_model or "deepseek-flash")
        return f"deepseek:{model}"
    if value == "codex_http":
        model = {"backend": llm.model or llm.codex_model,
                 "fallback": llm.codex_model or llm.model}.get(role, llm.focus_model or llm.model)
        return f"codex_http:{model or DEFAULT_CODEX}"
    if value not in BUILTIN and (listed := models(cfg, value)) and listed[0]:
        return f"{value}:{listed[0]}"     # a custom service without a model: its first one
    return value


def ready(cfg, value: str) -> tuple[bool, str]:
    name = explicit(cfg, value).partition(":")[0]
    if name in BUILTIN or any(p["name"] == name for p in custom(cfg)):
        return status(cfg, name)
    return True, ""                       # legacy backends (anthropic, openai_compat, echo): as configured


def label(cfg, value: str) -> str:
    name, _, model = explicit(cfg, value).partition(":")
    service = BUILTIN[name]["label"] if name in BUILTIN else name
    return f"{service} · {model or '默认模型'}"


def choices(cfg, allow_same: bool = False) -> list[tuple[str, str]]:
    """What a role can be set to: every model of every service, built-ins first."""
    out = [("", "同主循环")] if allow_same else []
    for name in [*BUILTIN, *(p["name"] for p in custom(cfg))]:
        ok, why = status(cfg, name)
        for model in models(cfg, name) or [""]:
            value = f"{name}:{model}" if model else name
            out.append((value, label(cfg, value) + ("" if ok else f"（{why}）")))
    for value in in_use(cfg):              # whatever is set now stays selectable, even if unusual
        if value and value not in dict(out):
            out.append((value, value))
    return out


def view(cfg) -> list[dict]:
    """The console's list: built-ins (fixed name, status, key only where there is one), then custom."""
    out = []
    for name, spec in BUILTIN.items():
        ok, why = status(cfg, name)
        key = str(saved(cfg, name).get("api_key") or "")
        out.append({"name": name, "builtin": True, "label": spec["label"], "kind": spec["kind"], "hint": spec["hint"],
                    "base_url": spec.get("base_url", ""), "models": models(cfg, name), "ready": ok, "note": why,
                    "has_key": bool(spec.get("key_env") and cfg.secret(spec["key_env"])),
                    "key_source": key_source(cfg, name), "key_env": spec.get("key_env", ""),
                    "key_tail": key[-4:] if len(key) >= 8 else ""})
    for p in custom(cfg):
        key = str(p.get("api_key") or "")
        ok, why = status(cfg, p["name"])
        out.append({"name": p["name"], "builtin": False, "label": p["name"], "kind": "openai",
                    "base_url": p.get("base_url", ""), "models": [m for m in p.get("models") or [] if m],
                    "ready": ok, "note": why,
                    "has_key": bool(key or (p.get("api_key_env") and cfg.secret(p["api_key_env"]))),
                    "key_tail": key[-4:] if len(key) >= 8 else ""})
    return out


ROLES = {"focus": ("focus_backend", "focus_fallback"), "writer": ("writer_backend", "writer_fallback"),
         "backend": ("backend", "fallback")}


def backups(cfg, role: str) -> tuple[list[str], bool]:
    """A role's backups as "service:model", in order, and whether they are implied (the list was never
    set, so the old automatic behaviour applies: the main loop falls back to DeepSeek when there is a
    key, the writer to the main loop's own chain)."""
    llm = cfg.llm
    listed = getattr(llm, ROLES[role][1])
    if listed is not None:
        return [explicit(cfg, v, "fallback") for v in listed if str(v).strip()], False
    if role == "focus":
        return ([f"deepseek:{llm.deepseek_model or 'deepseek-flash'}"] if cfg.secret("DEEPSEEK_API_KEY") else []), True
    if role == "writer":
        return chain(cfg, "focus"), True
    return [], False


def chain(cfg, role: str) -> list[str]:
    """Primary first, then its backups, each once. The writer's chain is empty when it writes with the
    main loop's model ("" = same as the main loop)."""
    value = getattr(cfg.llm, ROLES[role][0]) or ("deepseek" if role == "focus" else "")
    if not value:
        return []
    primary = explicit(cfg, value, "backend" if role == "backend" else "focus")
    rest, _ = backups(cfg, role)
    return list(dict.fromkeys([primary, *rest]))


def in_use(cfg) -> list[str]:
    llm = cfg.llm
    pairs = [(llm.focus_backend, "focus"), (llm.writer_backend, "focus"), (llm.backend, "backend"),
             *((v, "fallback") for v in [*llm.fallback, *(llm.focus_fallback or []), *(llm.writer_fallback or [])])]
    return [explicit(cfg, v, role) for v, role in pairs if v]


def draw_models(cfg) -> list[str]:
    """Subscription models draw_meme tries in order ([llm] draw_model + draw_fallback, bare model
    names); the `codex exec` CLI comes after them all."""
    llm = cfg.llm
    primary = llm.draw_model or llm.focus_model or llm.codex_model or "gpt-6-luna"
    names = [str(v).strip().removeprefix("codex_http:") for v in [primary, *(llm.draw_fallback or [])]]
    return list(dict.fromkeys(n for n in names if n))


def draw_choices(cfg) -> list[tuple[str, str]]:
    """Drawing only works on the ChatGPT subscription: its models, from the service list."""
    return [(v, label) for v, label in choices(cfg) if v.startswith("codex_http:")]
