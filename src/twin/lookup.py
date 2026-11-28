"""Before answering, the agent decides for itself what to look up.

A person replying to a message may scroll up ("did we talk about this?"),
check another chat ("what did 老王 say about it?"), recall what they know about
someone, or quickly search the web. `deliberate` gives the model those as
tools: it sees the conversation and lists the look-ups it wants (or none); the
results are added to the scene as `looked_up` before the decision. Up to two
rounds, so a first result can prompt a follow-up.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import Counter

log = logging.getLogger(__name__)

PROMPT = """你马上要替主人回这条消息。回复前你可以先翻资料，像人会往上翻聊天记录、去别的聊天里看看、回想一下这个人、上网查一下。
可用工具：
- history: 搜这个聊天更早的记录，{"tool":"history","query":"关键词"}
- other_chat: 看别的聊天（按备注名/群名），{"tool":"other_chat","name":"名字","query":"可选关键词"}
- memory: 回想关系记忆和之前上网看到的东西，{"tool":"memory","query":"关键词"}
- web: 上网查事实或新闻（慢，真需要才用），{"tool":"web","query":"要查的问题"}
- browser: 从给定的公开网页开始读，{"tool":"browser","url":"https://…","query":"要核实的点"}
- python: 写一小段 Python 做计算并用 print 输出，{"tool":"python","code":"print(17*23)"}
只调用 available_tools 列出的工具。有 required_tool 就先用它。外部搜索的 query 只带公开的主题和事实，不带联系人身份或私聊原话。
只有真能让回复更对、更像主人时才查；闲聊、表情、简单接话不用查。已经查过的结果在 looked_up 里。
只输出 JSON：{"lookups": []} 或 {"lookups": [{"tool": "...", ...}]}，最多 3 个。"""


def _grams(text: str) -> Counter:
    s = "".join(text.split()).casefold()
    return Counter(s[i:i + 2] for i in range(len(s) - 1))


def _search(messages, query: str, limit: int = 8):
    q = _grams(query)
    if not q:
        return []
    scored = []
    for m in messages:
        if not m.text:
            continue
        g = _grams(m.text)
        score = sum((q & g).values())
        if score:
            scored.append((score, m.ts, m))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [x[2] for x in scored[:limit]]


def _line(m) -> str:
    who = "主人" if m.outgoing and not m.by_agent else ("agent" if m.by_agent else m.sender_name or "对方")
    return f"{time.strftime('%m-%d %H:%M', time.localtime(m.ts))} {who}: {m.text[:120]}"


class Lookup:
    def __init__(self, agent):
        self.agent = agent

    async def run(self, scene, tool: dict) -> dict:
        name = tool.get("tool")
        store = self.agent.store
        cfg = self.agent.cfg
        sandbox = cfg.wechat.instance.startswith("sandbox:") and scene.key[0] == "wechat"
        query = str(tool.get("query", ""))[:400 if name in {"web", "browser"} else 80]
        if name == "python" and cfg.agent.python_tools:
            from .tools.python import evaluate

            code = tool.get("code")
            if not isinstance(code, str):
                return {"tool": name, "error": "Python code must be text"}
            try:
                return {"tool": name, "output": await evaluate(code)}
            except (OSError, ValueError, TimeoutError) as error:
                return {"tool": name, "error": str(error)[:300]}
        if name == "history":
            older = store.recent(scene.key, 3000)
            shown = {h["id"] for h in scene.data.get("history", [])}
            hits = [m for m in _search(older, query) if m.msg_id not in shown]
            return {"tool": "history", "query": query, "found": [_line(m) for m in sorted(hits, key=lambda m: m.ts)]}
        if name == "other_chat" and not sandbox:
            title = str(tool.get("name", ""))[:40]
            if not title:
                return {"tool": "other_chat", "error": "need a name"}
            rows = store.db.execute(
                "SELECT DISTINCT channel, chat FROM messages WHERE json_extract(payload,'$.chat_title') LIKE ? LIMIT 3",
                (f"%{title}%",)).fetchall()
            out = {}
            for channel, chat in rows:
                if (channel, chat) == scene.key:
                    continue
                msgs = store.recent((channel, chat), 400)
                picked = _search(msgs, query) if query else msgs[-12:]
                label = msgs[-1].chat_title if msgs else chat
                out[label] = [_line(m) for m in sorted(picked, key=lambda m: m.ts)][-12:]
            return {"tool": "other_chat", "name": title, "found": out or "没找到这个聊天"}
        if name == "memory":
            if sandbox:
                memory = store.impression(scene.key)
                return {"tool": name, "found": memory["text"][:250] if memory else "没有这位联系人的记忆"}
            found = []
            for (channel, chat) in store.chats():
                imp = store.impression((channel, chat))
                if imp and query and sum((_grams(query) & _grams(imp["text"])).values()) >= 2:
                    title = (store.recent((channel, chat), 1) or [None])[-1]
                    found.append(f"[{title.chat_title if title else chat}] {imp['text'][:200]}")
            for topic, payload in store.db.execute("SELECT topic, payload FROM findings ORDER BY ts DESC LIMIT 20"):
                if query and sum((_grams(query) & _grams(topic + payload)).values()) >= 2:
                    data = json.loads(payload)
                    found.append(f"[上网看到·{topic}] {str(data.get('quote',''))[:160]} {data.get('source','')}")
            return {"tool": "memory", "query": query, "found": found[:6] or "没想起来相关的"}
        if name in {"web", "browser"} and cfg.agent.web_access:
            from .tools import deepseek_search
            if name == "web" and deepseek_search.available(cfg):
                try:
                    found = await deepseek_search.web_search(cfg, query, timeout=18)
                    if found and found["sources"]:
                        return {"tool": "web", "query": query, "answer": found["answer"][:600],
                                "sources": [{"title": x["title"], "url": x["url"], "snippet": x["snippet"][:160]}
                                            for x in found["sources"][:4]]}
                except Exception as error:
                    log.info("deepseek search failed, using the browser (%s)", error)
            from .tools.runner import explore
            try:
                initial_url = str(tool.get("url", ""))[:2000] if name == "browser" else ""
                f = await asyncio.wait_for(explore(self.agent.llm, cfg.exploration, query or initial_url,
                                                   allow_python=False, initial_url=initial_url,
                                                   trace=lambda step: self.agent._trace(scene, "tool", {
                                                       "name": f"browser:{step}"})), 55)
            except Exception as error:
                return {"tool": name, "query": query, "error": type(error).__name__}
            return {"tool": name, "query": query,
                    "found": {"quote": f.quote, "source": f.source} if f else "没查到可靠结果"}
        return {"tool": str(name), "error": "unknown tool"}


async def deliberate(agent, scene, rounds: int = 2, required: str = "") -> list[dict]:
    """Let the model look things up before deciding; results go into scene.data['looked_up']."""
    looked: list[dict] = []
    lookup = Lookup(agent)
    cfg = agent.cfg
    allowed = {"history", "memory"}
    if not (cfg.wechat.instance.startswith("sandbox:") and scene.key[0] == "wechat"):
        allowed.add("other_chat")
    if cfg.agent.web_access:
        allowed.update(("browser", "web"))
    if cfg.agent.python_tools:
        allowed.add("python")
    if required:
        allowed.intersection_update((required,))
    for _ in range(rounds):
        data = dict(scene.data, looked_up=looked, available_tools=sorted(allowed), required_tool=required)
        try:
            raw = await asyncio.wait_for(agent.llm.complete(PROMPT, json.dumps(data, ensure_ascii=False)), 40)
            raw = raw.strip().removeprefix("```json").removesuffix("```").strip()
            tools = json.loads(raw[raw.find("{"):raw.rfind("}") + 1]).get("lookups", [])
        except Exception as error:
            log.info("lookup planning skipped (%s)", type(error).__name__)
            break
        tools = [t for t in tools if isinstance(t, dict) and isinstance(t.get("tool"), str)
                 and t["tool"] in allowed][:3]
        if not tools:
            break
        for tool in tools:
            agent._trace(scene, "tool", {"name": tool.get("tool"), "args": tool})
            result = await lookup.run(scene, tool)
            agent._trace(scene, "tool_result", result)
            looked.append(result)
        if required == "python" and any(result.get("output") for result in looked):
            break
    if looked:
        scene.data["looked_up"] = looked
    return looked
