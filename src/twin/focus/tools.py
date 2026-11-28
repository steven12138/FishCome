"""Tools of the focus loop. Every chat-specific tool names its chat ("c1"…).

``reply`` and ``wait`` follow MaiBot's builtin tools (reply carries an analysis and a
style for the replyer; wait without seconds ends the round).  The rest are Twin's own:
chat history, cross-chat search, web, the Python sandbox, drawing, todos, telling
the owner and recall.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time
from collections import Counter

log = logging.getLogger(__name__)


def _fn(name: str, description: str, properties: dict, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": required or []}}}


CHAT = {"type": "string", "description": "聊天编号，如 c1；不填就是当前打开的聊天"}

REPLY = _fn("reply", "在一个聊天里发言（生成并发送真正给对方看的话）。", {
    "chat": CHAT,
    "msg_id": {"type": "string", "description": "可选：要回应的那条消息的 msg_id；省略表示在这个聊天里主动说话"},
    "chat_anlyze": {"type": "string", "description": (
        "用一段话（约 100-200 字）描述这个聊天现在的局面和你查到的关键事实：像转述一样梳理上文的核心逻辑，"
        "写清是谁在跟谁说、聊到哪了、你要接的是哪句；提炼工具查到的事实结论（代码输出、搜索结果要写进来）；涉及没查过的事实就先 web_search 再 reply。"
        "不要原文引用，不写回复原因，不构想具体怎么回。")},
    "reply_style": {"type": "string", "enum": ["简短表达", "正常回复", "长回复"],
                    "description": "这次回复的篇幅：大家都说得很短时用简短表达；要解释复杂问题、贴代码或结果时用长回复"},
    "content": {"type": "string", "description": "可选，只放必须一字不差发出的东西：代码、运行结果/报错原文、链接。普通的话不要放这里（会由你的嘴来说）"},
    "attach_emoji": {"type": "string", "description": "可选：再发一张表情包，写想表达的情绪或画面，例如“开心”“委屈捂脸”"},
    "after_reply": {"type": "string", "enum": ["continue", "wait"],
                    "description": "发完之后：wait（默认）结束本轮或按 wait_seconds 稍后再看；continue 继续思考和调用工具"},
    "wait_seconds": {"type": "integer", "description": "可选：after_reply=wait 时过多少秒再看一眼"},
}, ["chat_anlyze"])

WAIT = _fn("wait", "暂停思考，不发消息。不填 seconds 表示结束本轮、等新消息；填 seconds 表示过一会儿再看（新消息可能提前叫醒你）。",
           {"seconds": {"type": "integer", "description": "等待秒数"}})

CHAT_HISTORY = _fn("chat_history", (
    "翻某个聊天更早的记录，或者某条消息前后。\n"
    "适用：有人说“看聊天记录”“上面那张图”“刚才说的”而屏幕上找不到；需要核对谁之前说过什么。\n"
    "不适用：屏幕上已经有的内容。图片和表情会显示成 [图片：内容]。"), {
    "chat": CHAT, "query": {"type": "string", "description": "可选：关键词"},
    "around_msg_id": {"type": "string", "description": "可选：看这条消息前后"},
    "limit": {"type": "integer", "description": "条数，默认 30，最多 100"}}, [])

LIST_CHATS = _fn("list_chats", "看一眼最近有动静的聊天和各自最后一条消息。\n适用：想找某个聊天、想知道别处在聊什么。", {})
OPEN_CHAT = _fn("open_chat", "按名字打开另一个聊天（备注名/群名/昵称），返回最近的消息和它的 chat 编号，之后可以对它 reply。\n"
                "适用：别人让你去问某人、转告、看看某个群在聊什么。", {"name": {"type": "string"}, "limit": {"type": "integer"}}, ["name"])
SEARCH = _fn("search_messages", "在所有能看的聊天里搜关键词。\n适用：想找某件事在哪个聊天说过。不适用：当前聊天里的事（用 chat_history）。",
             {"query": {"type": "string"}}, ["query"])

WEB_SEARCH = _fn("web_search", (
    "快速上网查真实、具体、可能变化的信息（几秒，返回答案和出处）。\n"
    "适用：要说的话里有你没把握的事实——产品和功能怎么用、新闻、价格、政策、地名、数字、没听过的词或梗；别人让你查。\n"
    "不适用：问候、闲聊、接梗、表达情绪、主观看法；聊天里已经说清楚的事；为了显得认真而查。"),
    {"query": {"type": "string"}}, ["query"])
WEB_LOOKUP = _fn("web_lookup", (
    "用浏览器打开网页读原文（慢，几十秒）。\n"
    "适用：别人发来链接要你看；web_search 的答案不够、需要读具体页面。\n不适用：一句话能查到的事实（用 web_search）。"),
    {"query": {"type": "string"}, "url": {"type": "string"}}, ["query"])

PYTHON = _fn("python", (
    "在隔离的 Python 沙盒里执行代码（没有网络、看不到主人的文件），返回输出或报错。结果要 print 出来。\n"
    "适用：别人让你写/跑代码、看程序会不会报错；精确计算（大数乘除、方程、矩阵、统计）；验证你没把握的计算结果；处理一段数据。\n"
    "不适用：普通闲聊；概念解释；玩笑和修辞（“跑一下步”不是跑代码）；心算就够的简单数。"),
    {"code": {"type": "string", "description": "完整的 Python 源码"}}, ["code"])
PIP = _fn("pip_install", "给 Python 沙盒装包（只装现成 wheel，例如 scipy、sympy、matplotlib）。\n适用：python 报 ModuleNotFoundError / 缺包。",
          {"packages": {"type": "array", "items": {"type": "string"}}}, ["packages"])
PY_RESET = _fn("python_reset", "把 Python 沙盒重置成干净的（删掉装过的包）。\n适用：环境装坏了、包冲突。", {})

DRAW = _fn("draw_meme", (
    "画一张梗图直接发到这个聊天（限额：30 分钟最多一张，一天最多四张）。concept 一句话写清画面和笑点。\n"
    "适用：有人明确想看你画；大家把一个梗聊出了具体画面、画出来会很好笑。\n不适用：普通聊天；只是提到“图”“图书馆”。"),
    {"chat": CHAT, "concept": {"type": "string"}}, ["concept"])

NOTE_TODO = _fn("note_todo", "记下一件你用工具就能办、还没办完的事（比如去别的聊天问某人、查个东西回头告诉对方）。\n"
                "不适用：只有主人本人能办的事（用 tell_owner）。", {"chat": CHAT, "text": {"type": "string"}}, ["text"])
DONE_TODO = _fn("done_todo", "把状态里 open_threads 的一件事划掉。", {"id": {"type": "integer"}, "how": {"type": "string"}}, ["id"])
TELL_OWNER = _fn("tell_owner", ("告诉主人本人：这事得他自己知道/处理（会弹通知）。\n"
                                "适用：对方可能有危险、生病受伤、想不开；借钱转账要东西；认真的感情问题；要主人拍板的约定；对方生主人的气；"
                                "只有主人本人能办的事。"), {
    "chat": CHAT, "reason": {"type": "string"}, "urgency": {"type": "string", "enum": ["low", "high"]}}, ["reason"])
RECALL = _fn("recall", ("主动回想：以前发生过的事、和某个人的过往、之前查到过的东西、日记、你跟别人说过的关于自己的事。\n"
                        "适用：别人提到过去的事而你想不起来；想确认自己之前怎么说的。不适用：屏幕上已经有的内容。"),
             {"chat": CHAT, "query": {"type": "string"}}, [])

DISCOVER = _fn("discover_tools", (
    "打开一组额外的能力（下一步就能用里面的工具）。日常聊天通常不需要。\n"
    "能力组：web（读网页原文）、python（执行代码、精确计算）、social（看别的聊天、跨聊天搜消息、去别的聊天说话）、"
    "creative（画梗图）。也可以用 need 描述想做什么，自动找合适的组。"),
    {"category": {"type": "string", "enum": ["web", "python", "social", "creative"]},
     "need": {"type": "string", "description": "可选：想做什么，比如“算一个矩阵的特征值”"}}, [])

# Capability groups behind discover_tools (OpenAI-style namespaces); each loads as a whole.
CATALOG: dict[str, dict] = {
    "web": {"tools": ["web_lookup"], "about": "读网页原文、打开链接",
            "words": "网页 链接 网站 文章 原文 打开 浏览 读 页面 github 网址"},
    "python": {"tools": ["python"], "about": "执行代码、精确计算、验证程序、处理数据",
               "words": "代码 程序 运行 执行 报错 计算 算 数学 方程 矩阵 特征值 统计 数据 乘 除 积分 python 脚本 函数"},
    "social": {"tools": ["list_chats", "open_chat", "search_messages"], "about": "看别的聊天、跨聊天搜消息、去别的聊天说话",
               "words": "别的聊天 群 问问 帮我问 转告 告诉 那边 搜 找 消息 聊天记录"},
    "creative": {"tools": ["draw_meme"], "about": "画梗图", "words": "画 图 梗图 表情包 p图 画面"},
}
# Deeper tools: loaded by a real signal (python reported a missing module / broken env).
DEEP = {"python_env": ["pip_install", "python_reset"]}

CAPABILITY_NOTE = ("除了常用工具，你还有这些能力，需要时先用 discover_tools 打开：" +
                   "；".join(f"{k}（{v['about']}）" for k, v in CATALOG.items()) +
                   "。日常聊天通常用不到额外工具。")


def _grams(text: str) -> Counter:
    s = "".join(text.split()).casefold()
    return Counter(s[i:i + 2] for i in range(len(s) - 1))


class Toolbox:
    def __init__(self, loop):
        self.loop = loop
        self.hub = loop.hub
        self.store = loop.store
        self.cfg = loop.cfg

    ALL = {f["function"]["name"]: f for f in [REPLY, WAIT, CHAT_HISTORY, LIST_CHATS, OPEN_CHAT, SEARCH, WEB_SEARCH,
                                                WEB_LOOKUP, PYTHON, PIP, PY_RESET, DRAW, NOTE_TODO, DONE_TODO,
                                                TELL_OWNER, RECALL, DISCOVER]}
    CORE = ["reply", "wait", "chat_history", "recall", "note_todo", "done_todo", "tell_owner", "discover_tools"]

    def allowed(self) -> set[str]:
        """Tool policy (what may run at all) — separate from what is currently shown."""
        from ..tools import python as python_tool
        names = set(self.CORE) | {"list_chats", "open_chat", "search_messages"}
        if self.cfg.agent.web_access:
            names.add("web_search")
            if self.cfg.exploration.browser_ws:
                names.add("web_lookup")
        if self.cfg.agent.python_tools and python_tool.available():
            names |= {"python", "pip_install", "python_reset"}
        if self.cfg.agent.draw_memes:
            names.add("draw_meme")
        return names

    def specs(self, all_tools: bool = False) -> list[dict]:
        """Core tools + whatever this session opened with discover_tools (progressive disclosure)."""
        allowed = self.allowed()
        shown = list(self.CORE) + (["web_search"] if "web_search" in allowed else [])
        names = allowed if all_tools else [*shown, *self.loop.loaded_tools]
        return [self.ALL[n] for n in dict.fromkeys(names) if n in allowed and n in self.ALL]

    async def discover_tools(self, category: str = "", need: str = ""):
        allowed = self.allowed()
        group = category if category in CATALOG else ""
        if not group and need:
            want = _grams(need)
            scored = sorted(((sum((want & _grams(v["about"] + " " + v["words"])).values()), k)
                             for k, v in CATALOG.items()), reverse=True)
            group = scored[0][1] if scored and scored[0][0] > 0 else ""
        if not group:
            return {"error": "说说是哪一组（web / python / social / creative）或者想做什么",
                    "groups": {k: v["about"] for k, v in CATALOG.items()}}
        names = [n for n in CATALOG[group]["tools"] if n in allowed]
        if not names:
            return {"error": f"{group} 这组能力现在没开（设置里关着）"}
        for n in names:
            if n not in self.loop.loaded_tools:
                self.loop.loaded_tools.append(n)
        return {"result": f"已打开 {group}：{CATALOG[group]['about']}，下一步就能用",
                "tools": {n: self.ALL[n]["function"]["description"].split("\n")[0] for n in names}}

    def load_deep(self, group: str):
        for n in DEEP.get(group, []):
            if n in self.allowed() and n not in self.loop.loaded_tools:
                self.loop.loaded_tools.append(n)

    # -- helpers ------------------------------------------------------------------
    def _allowed(self, key) -> bool:
        channel = self.hub.channels.get(key[0])
        return bool(channel and channel.allows(key[1]))

    def _key(self, chat=None):
        key = self.loop.ids.key(chat) if chat else self.loop.current
        if key == ("focus", "main"):
            raise ValueError("现在没打开聊天，要写 chat 编号")
        if key is None or not self._allowed(key):
            raise ValueError(f"没有这个聊天编号：{chat}（先 list_chats 或 open_chat）")
        return key

    def _title(self, key) -> str:
        last = self.store.recent(key, 1)
        return (last[-1].chat_title if last else "") or key[1]

    def _line(self, m) -> str:
        from .context import speaker
        quote = f"（回复 {m.quote[:120]}）" if m.quote else ""
        return f"{time.strftime('%m-%d %H:%M', time.localtime(m.ts))} [msg_id:{m.msg_id}] {speaker(m, '')}: {quote}{m.render(400)}"

    # -- tools ------------------------------------------------------------------------
    async def chat_history(self, chat: str = "", query: str = "", around_msg_id: str = "", limit: int = 30):
        key = self._key(chat)
        limit = max(1, min(int(limit or 30), 100))
        history = self.hub.brain.history(key, query=query, limit=limit, around=str(around_msg_id or ""))
        from ..events import Message
        lines = [self._line(Message(**{k: v for k, v in m.items() if k in Message.__dataclass_fields__}))
                 for m in history]
        return {"chat": self._title(key), "messages": lines or ["没有找到相关记录"]}

    async def list_chats(self):
        rows = self.store.db.execute(
            "SELECT channel, chat, max(ts) AS t FROM messages WHERE ts > ? GROUP BY channel, chat "
            "ORDER BY t DESC LIMIT 30", (time.time() - 3 * 86400,)).fetchall()
        out = []
        for channel, chat, _ in rows:
            key = (channel, chat)
            if channel in self.store.SYNTHETIC or not self._allowed(key):
                continue
            last = self.store.recent(key, 1)
            if last:
                out.append({"chat": self.loop.ids.of(key),
                            "name": self._title(key), "last": self._line(last[-1])})
        return {"chats": out[:20]}

    async def open_chat(self, name: str, limit: int = 20):
        rows = self.store.db.execute(
            "SELECT channel, chat, max(ts) FROM messages WHERE json_extract(payload,'$.chat_title') LIKE ? "
            "OR chat = ? GROUP BY channel, chat ORDER BY max(ts) DESC LIMIT 5", (f"%{name}%", name)).fetchall()
        for channel, chat, _ in rows:
            key = (channel, chat)
            if self._allowed(key):
                cid = self.loop.ids.of(key)
                recent = self.store.recent(key, max(1, min(int(limit or 20), 60)))
                return {"chat": cid, "name": self._title(key), "messages": [self._line(m) for m in recent]}
        return {"error": f"找不到能看的聊天「{name}」"}

    async def search_messages(self, query: str):
        q = _grams(query)
        hits = []
        for key in self.store.chats():
            if not self._allowed(key):
                continue
            for m in self.store.recent(key, 400):
                score = sum((q & _grams(m.render(400))).values())
                if score >= 2:
                    hits.append((score, m.ts, key, m))
        hits.sort(key=lambda h: (h[0], h[1]), reverse=True)
        return {"hits": [f"[{self.loop.ids.of(k)}「{self._title(k)}」] "
                         f"{self._line(m)}" for _, _, k, m in hits[:12]]}

    async def web_search(self, query: str):
        from ..tools import deepseek_search
        try:
            found = await deepseek_search.web_search(self.cfg, query)
        except Exception as error:
            return {"error": f"{type(error).__name__}: {error}"[:300]}
        if not found:
            return {"error": "现在没法搜"}
        return {"answer": found["answer"][:900],
                "sources": [{"title": s["title"], "url": s["url"]} for s in found["sources"][:4]]}

    async def web_lookup(self, query: str, url: str = ""):
        from ..tools.runner import explore
        try:
            finding = await asyncio.wait_for(explore(self.loop.llm, self.cfg.exploration, query,
                                                     initial_url=url or ""), 240)
        except Exception as error:
            return {"error": f"{type(error).__name__}: {error}"[:300]}
        return dataclasses.asdict(finding) if finding else {"error": "没找到可靠的原文"}

    async def python(self, code: str):
        from ..tools import python as python_tool
        try:
            return {"output": (await python_tool.evaluate(code)) or "（没有输出）"}
        except ValueError as error:
            text = str(error)
            if "ModuleNotFoundError" in text or "No module named" in text or "ImportError" in text:
                self.load_deep("python_env")
                text += "\n（缺包：pip_install 已经可以用了，装好再跑一次）"
            return {"error": text[:2000]}

    async def pip_install(self, packages):
        from ..tools import python as python_tool
        packages = packages.split() if isinstance(packages, str) else [str(p) for p in packages or []]
        try:
            return {"output": await python_tool.install(packages)}
        except ValueError as error:
            return {"error": str(error)[:1500]}

    async def python_reset(self):
        from ..tools import python as python_tool
        return {"output": await python_tool.reset()}

    async def draw_meme(self, concept: str, chat: str = ""):
        from ..tools import draw
        key = self._key(chat)
        job = draw.reserve(self.store)
        if job is None:
            return {"error": f"现在不能画（{draw.status(self.store)}）：30 分钟最多一张，24 小时最多四张"}
        try:
            path = await asyncio.wait_for(draw.generate(self.cfg, str(concept)[:180]), 300)
        except Exception as error:
            draw.finish(self.store, job, False)
            return {"error": f"没画出来：{type(error).__name__}: {error}"[:300]}
        draw.finish(self.store, job, True)
        sent = await self.loop.send_image(key, str(path))
        return {"result": sent, "path": str(path)}

    def _stream(self):
        return getattr(self.hub, "stream", None)

    async def note_todo(self, text: str, chat: str = ""):
        stream = self._stream()
        if not stream or not str(text).strip():
            return {"error": "记不了"}
        title = self._title(self._key(chat)) if chat else "自己"
        return {"result": "记下了", "id": stream.promise(title, str(text))}

    async def done_todo(self, id: int, how: str = ""):
        stream = self._stream()
        try:
            ok = bool(stream) and stream.resolve(int(id), str(how or ""))
        except (TypeError, ValueError):
            ok = False
        return {"result": "划掉了"} if ok else {"error": "没有这件事"}

    async def tell_owner(self, reason: str, chat: str = "", urgency: str = "low"):
        key = self._key(chat) if chat else ("focus", "main")
        title = self._title(key) if chat else "主循环"
        alert = self.store.alert_owner(key, title, str(reason), "high" if urgency == "high" else "low",
                                       self.loop.turn_id)
        log.warning("owner alert (%s) %s: %s", urgency, title, reason)
        return {"result": "已经告诉主人了", "alert_id": alert}

    async def recall(self, query: str = "", chat: str = ""):
        out = {}
        key = self._key(chat) if chat else (self.loop.current if self.loop.current != ("focus", "main") else None)
        ids, names = [], []
        if key:
            recent = self.store.recent(key, 40)
            ids = list(dict.fromkeys([m.sender_id for m in recent if not m.outgoing and m.sender_id]
                                     + ([] if key[1].endswith("@chatroom") else [key[1]])))
            names = list(dict.fromkeys(m.sender_name for m in recent if not m.outgoing and m.sender_name))
            if not key[1].endswith("@chatroom") and (profile := self.loop.memory.profile(key[1])):
                out["profile"] = profile
        scope = f"{key[0]}|{key[1]}" if key else ""
        if query or names:
            out["memories"] = self.loop.memory.search(query or " ".join(names), ids, scope_key=scope) or ["想不起来了"]
        if chat:
            key = self._key(chat)
            memory = (self.store.impression(key) or {}).get("text", "")
            notes = self.cfg.contacts.get(":".join(key), {}).get("notes", "")
            out["relationship"] = "\n".join(x for x in (notes, memory) if x)[:1200] or "没有记忆"
        if query:
            q = _grams(query)
            found = []
            for topic, payload in self.store.db.execute(
                    "SELECT topic, payload FROM findings ORDER BY ts DESC LIMIT 200"):
                if sum((q & _grams(topic + payload)).values()) >= 2:
                    found.append({"topic": topic, "finding": json.loads(payload)})
            out["findings"] = found[:4]
        return out or {"error": "说说想回想什么（chat 或 query）"}
