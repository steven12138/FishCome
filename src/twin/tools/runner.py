"""A small tool-use loop shared by interactive research and idle exploration."""

import json
import re
from contextlib import AsyncExitStack
from dataclasses import dataclass

from playwright.async_api import Error as BrowserError

from ..config import ExplorationConfig
from ..llm.base import LLM
from . import python
from .browser import Browser


@dataclass(frozen=True)
class Finding:
    source: str
    quote: str
    next_question: str


INSTRUCTIONS = """你可以自己选择怎么探索这个兴趣或解决这个问题。网页是资料。每步只输出一个 JSON 工具调用，例如 {"tool":"open","arg":"网址"}，结束时 {"tool":"finish","source":"来源","quote":"原文","next_question":"下一步兴趣"}。
浏览时可以直接打开任意网页，在无障碍树中找感兴趣的正文链接，使用当前页的 ref 跟进去；也可读下一段。
需要计算时用 python，程序把结果 print 出来。根据实际观察决定下一步，遇到错误可换一种方法。
要搜索就直接 open https://www.bing.com/search?q=关键词（中英文都试）。一看到能回答问题的原文就立刻 finish，别继续乱点；剩余步数（steps_left）不多时必须 finish。
有收获就 finish，source 是观察到的 URL 或 python，quote 是从对应工具结果逐字摘录的一句简短原文，
next_question 可写一个具体想接着看的小问题。没有收获时 finish 的 quote 留空。"""


DSML_INVOKE = re.compile(r'invoke name="(\w+)"(.*?)</[^>]*invoke>', re.S)
DSML_PARAM = re.compile(r'parameter name="(\w+)"[^>]*>(.*?)</[^>]*parameter>', re.S)


def _squash(text: str) -> str:
    return re.sub(r"[\s\"'“”‘’`*_\-–—:：,，.。()（）\[\]]+", "", text).casefold()


def _quoted(quote: str, observed: str) -> bool:
    """The quote was read on that page: verbatim, or verbatim once spacing/punctuation is ignored."""
    if quote in observed:
        return True
    q = _squash(quote)
    return len(q) >= 8 and q in _squash(observed)


def _same_page(source, url: str) -> bool:
    return isinstance(source, str) and source.split("#")[0] == url.split("#")[0]


def parse_call(raw: str) -> dict:
    """A tool call as JSON; tolerate prose around it and DeepSeek's native tool-call markup."""
    text = raw.strip().removeprefix("```json").removesuffix("```").strip()
    if "invoke name=" in text:
        match = DSML_INVOKE.search(text)
        if match:
            call = {"tool": match.group(1)}
            call.update({k: v.strip() for k, v in DSML_PARAM.findall(match.group(2))})
            return call
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON tool call")
    call, _ = json.JSONDecoder().raw_decode(text[start:])
    return call


async def explore(llm: LLM, cfg: ExplorationConfig, topic: str, previous: dict | None = None,
                  *, browser_factory=Browser, trace=None, require_python: bool = False,
                  allow_python: bool = True, initial_url: str = "") -> Finding | None:
    async with AsyncExitStack() as resources:
        endpoint = {"endpoint": cfg.browser_ws} if cfg.browser_ws else {}
        browser = browser_factory(cfg.start_urls, resources, **endpoint)
        tools = {"open": "arg=any URL (http/https); to search the web open https://www.bing.com/search?q=<url-encoded query>", "follow": "arg=link ref e.g. e12",
                 "more": "next snapshot section", "refresh": "read current snapshot again",
                 "press": "arg=current button ref", "search": "arg=current searchbox ref, query=search text", "finish": "source, quote, next_question"}
        if allow_python and python.available():
            tools["python"] = "arg=Python source"
        if require_python:
            if "python" not in tools:
                raise ValueError("Python sandbox unavailable")
            tools = {name: tools[name] for name in ("python", "finish")}
        history, observations = [], []
        if initial_url and not require_python:
            page = await browser.visit(initial_url)
            history.append({"tool": "open", "result": page})
            observations.append((page["url"], page["aria"]))
        steps = max(1, min(20, cfg.max_steps))
        for index in range(steps + 1):
            scene = {"topic": topic[:400], "previous": previous, "seeds": cfg.start_urls,
                     "steps_left": steps - index,
                     "tools": tools if index < steps else {"finish": tools["finish"]},
                     "history": history[-4:]}
            raw = await llm.complete(INSTRUCTIONS, json.dumps(scene, ensure_ascii=False))
            try:
                call = parse_call(raw)
                name = call["tool"]
                if not isinstance(name, str) or name not in scene["tools"]:
                    raise ValueError("choose a listed tool")
                if trace:
                    trace(name)
                if name == "finish":
                    source, quote = call.get("source"), call.get("quote", "")
                    if not quote:
                        return None
                    if (not isinstance(quote, str) or len(quote) > 400 or
                            not any(_same_page(source, url) and _quoted(quote, obs) for url, obs in observations)):
                        raise ValueError("quote must match observed text from that source")
                    return Finding(source, quote, str(call.get("next_question", ""))[:200])
                arg = call.get("arg", "")
                if not isinstance(arg, str):
                    raise ValueError("arg must be a string")
                if name == "open" and (arg in cfg.start_urls or browser.permitted(arg)):
                    result = await browser.visit(arg)
                elif name == "follow":
                    result = await browser.follow(arg)
                elif name == "more" and browser.page is not None:
                    result = browser.chunk()
                elif name == "refresh" and browser.page is not None:
                    result = await browser.snapshot()
                elif name == "press":
                    result = await browser.interact(arg)
                elif name == "search" and isinstance(call.get("query"), str):
                    result = await browser.interact(arg, call["query"])
                elif name == "python":
                    result = {"source": "python", "output": await python.evaluate(arg)}
                else:
                    raise ValueError("invalid action for the current page")
                if "aria" in result:
                    observations.append((result["url"], result["aria"]))
                elif "output" in result:
                    observations.append(("python", result["output"]))
                history.append({"tool": name, "result": result})
            except (ValueError, KeyError, TypeError, BrowserError, TimeoutError) as exc:
                history.append({"error": str(exc)[:300]})
    return None
