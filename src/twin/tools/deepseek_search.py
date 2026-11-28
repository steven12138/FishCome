"""DeepSeek's built-in web search (server-side tool on Chat Completions).

One request: DeepSeek searches (and reads links) on its side and answers with
citations. The search itself is not billed, only tokens. Much cheaper and more
reliable than driving a headless browser through search engines that serve
CAPTCHAs. Returns {"answer", "sources": [{title, url, snippet, published_at}]}.
"""

from __future__ import annotations

import httpx

from ..config import Config

SEARCH_MODEL = "deepseek-flash"


def _connection(cfg: Config) -> tuple[str, str | None]:
    base_url = (cfg.llm.base_url or "").rstrip("/")
    if cfg.llm.backend == "openai_compat" and "deepseek" in base_url and cfg.secret(cfg.llm.api_key_env):
        return base_url, cfg.secret(cfg.llm.api_key_env)
    return "https://api.deepseek.com", cfg.secret("DEEPSEEK_API_KEY")


def available(cfg: Config) -> bool:
    return bool(_connection(cfg)[1])


async def web_search(cfg: Config, query: str, deep: bool = False, timeout: float = 90) -> dict | None:
    base_url, key = _connection(cfg)
    if not key:
        return None
    url = base_url + "/chat/completions"
    body = {"model": SEARCH_MODEL, "thinking": {"type": "enabled" if deep else "disabled"},
            "tools": [{"type": "deepseek_web_search"}, {"type": "deepseek_read_url"}],
            "messages": [{"role": "user", "content": query[:800]}]}
    async with httpx.AsyncClient(timeout=timeout) as client:
        r = await client.post(url, json=body, headers={"Authorization": f"Bearer {key}"})
    if r.status_code != 200:
        raise RuntimeError(f"deepseek search {r.status_code}: {r.text[:200]}")
    message = r.json()["choices"][0]["message"]
    sources, seen = [], set()
    for step in message.get("server_tool_calls") or []:
        for call in step.get("calls", []):
            for s in call.get("sources", []) or []:
                if s.get("url") and s["url"] not in seen:
                    seen.add(s["url"])
                    sources.append({k: s.get(k, "") for k in ("title", "url", "snippet", "published_at")})
    cited = [a.get("url") for a in message.get("annotations") or [] if a.get("url")]
    # Cited sources first.
    sources.sort(key=lambda s: (s["url"] not in cited, cited.index(s["url"]) if s["url"] in cited else 0))
    return {"answer": (message.get("content") or "").strip(), "sources": sources[:6]}
