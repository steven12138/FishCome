"""Web search that returns real pages, not a model's summary of them.

Providers, merged and de-duplicated:
* keyed APIs when a key is in .env: BOCHA_API_KEY (博查, made for Chinese AI search) and
  TAVILY_API_KEY — the best quality, optional;
* a local SearXNG (scripts/twin-search.sh, `[exploration] search_url`): 360 搜索 finds the Chinese
  blogs (博客园, CSDN, 洛谷) that matter for many questions;
* the browser container's real Bing page (cn.bing.com) with snippets.
Nothing is scored or filtered here: the model reads titles and snippets and decides what to open
(web_lookup / browse).
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack

import httpx

log = logging.getLogger(__name__)


async def _bocha(key: str, query: str) -> list[dict]:
    async with httpx.AsyncClient(timeout=12) as http:
        r = await http.post("https://api.bochaai.com/v1/web-search", headers={"Authorization": f"Bearer {key}"},
                            json={"query": query[:400], "summary": True, "count": 8})
        r.raise_for_status()
        data = r.json()
    pages = ((data.get("data") or data).get("webPages") or {}).get("value") or []
    return [{"title": p.get("name", ""), "url": p.get("url", ""), "engine": "bocha",
             "snippet": (p.get("summary") or p.get("snippet") or "")[:400], "date": p.get("datePublished", "")}
            for p in pages if p.get("url")]


async def _tavily(key: str, query: str) -> list[dict]:
    async with httpx.AsyncClient(timeout=15) as http:
        r = await http.post("https://api.tavily.com/search", headers={"Authorization": f"Bearer {key}"},
                            json={"query": query[:400], "max_results": 8, "search_depth": "basic"})
        r.raise_for_status()
        data = r.json()
    return [{"title": p.get("title", ""), "url": p.get("url", ""), "engine": "tavily",
             "snippet": (p.get("content") or "")[:400]} for p in data.get("results") or [] if p.get("url")]


async def _searxng(base: str, query: str) -> list[dict]:
    async with httpx.AsyncClient(timeout=12) as http:
        r = await http.get(base.rstrip("/") + "/search",
                           params={"q": query[:400], "format": "json", "language": "zh-CN",
                                   "engines": "360search,sogou"})   # its bing engine returns noise
        r.raise_for_status()
        data = r.json()
    return [{"title": p.get("title", ""), "url": p.get("url", ""), "engine": "searxng/" + p.get("engine", ""),
             "snippet": (p.get("content") or "")[:400], "date": p.get("publishedDate") or ""}
            for p in data.get("results") or [] if p.get("url")]


async def _bing(endpoint: str, query: str) -> list[dict]:
    from .browser import Browser
    async with AsyncExitStack() as resources:
        browser = Browser([], resources, endpoint=endpoint)
        found = await asyncio.wait_for(browser.search_public(query), 30)
    return [{**p, "engine": "bing"} for p in found]


async def search(cfg, query: str) -> dict:
    """{results: [{title, url, snippet, engine}], engines, failed}: every provider's hits, interleaved,
    exact-duplicate URLs once. Which ones are relevant and worth opening is the model's call."""
    jobs = []
    if key := cfg.secret("BOCHA_API_KEY"):
        jobs.append(("bocha", _bocha(key, query)))
    if key := cfg.secret("TAVILY_API_KEY"):
        jobs.append(("tavily", _tavily(key, query)))
    if base := getattr(cfg.exploration, "search_url", ""):
        jobs.append(("searxng", _searxng(base, query)))
    if cfg.exploration.browser_ws:
        jobs.append(("bing", _bing(cfg.exploration.browser_ws, query)))
    outcomes = await asyncio.gather(*(job for _, job in jobs), return_exceptions=True)
    lists, used, failed = [], [], []
    for (name, _), outcome in zip(jobs, outcomes):
        if isinstance(outcome, Exception):
            failed.append(f"{name}: {type(outcome).__name__}")
            log.info("search provider %s failed: %s", name, outcome)
        elif outcome:
            lists.append(outcome)
            used.append(name)
    # Interleave providers (best first), drop duplicate URLs.
    merged, seen = [], set()
    for rank in range(max((len(x) for x in lists), default=0)):
        for results in lists:
            if rank < len(results):
                item = results[rank]
                url = item["url"].split("#")[0].rstrip("/")
                if url not in seen and item.get("title"):
                    seen.add(url)
                    merged.append(item)
    return {"results": merged[:12], "engines": used, "failed": failed}
