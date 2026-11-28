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

REPLY = _fn("reply", "在一个聊天里发言；先想清社交行为，再把表达意图交给嘴。", {
    "chat": CHAT,
    "msg_id": {"type": "string", "description": "可选：要回应的那条消息的 msg_id；省略表示在这个聊天里主动说话"},
    "chat_anlyze": {"type": "string", "description": (
        "用一段话（约 100-200 字）描述局面和事实：谁在跟谁说、聊到哪、你要接的是哪句；"
        "工具查到的事实结论写进来。只写局面/事实，不要写完整答案，不要构想说出口的话。")},
    "other_intention": {"type": "string", "description": "对方想干什么：问问题 / 开玩笑 / 分享 / 求帮忙 / 只是说话…"},
    "self_intention": {"type": "string", "description": "你自己此刻想干什么、什么态度：想认真答 / 只想接一句 / 觉得好笑 / 不想做 / 想逗他…"},
    "speech_intention": {"type": "string", "description": "这句话想达到什么目的（不是内容）：回答核心 / 调侃回去 / 拒绝 / 换话题…"},
    "dialogue_act": {"type": "string", "enum": ["answer", "partial_answer", "acknowledge", "reaction", "joke",
                                                "tease", "disagree", "refuse", "self_disclosure", "topic_shift",
                                                "defer", "silence"],
                     "description": "你选择的对话行为；silence 不发消息（等同 wait）"},
    "stance": {"type": "string", "description": "你的态度/情绪，一句话"},
    "effort": {"type": "string", "enum": ["minimal", "low", "medium", "high"],
               "description": "愿意为这次交流投入多少；minimal=只给一个自然反应"},
    "cognitive_mode": {"type": "string", "enum": ["minimal", "acknowledge", "casual_question", "casual_statement",
                                                   "discussion", "deliberate_answer", "silence"],
                       "description": "认知投入模式；简单反应用 minimal/acknowledge，别每次都搞完整社交结构"},
    "target_length": {"type": "string", "description": "目标长度：一个词 / 一句 / 1-2句 / 2-3句 / 长一点"},
    "personal_knowledge": {"type": "string", "enum": ["not_applicable", "expert", "familiar", "partial",
                                                      "heard_of", "unknown", "misunderstood"],
                           "description": "你对这个话题的个人知识程度（不是模型知识）；社交闲聊填 not_applicable"},
    "knowledge_topic": {"type": "string", "description": "可选：这个知识问题的话题名（用于查你的个人知识记忆）"},
    "certainty": {"type": "string", "enum": ["sure", "think_so", "unsure", "no_idea"],
                  "description": ("你对要说出口的事实/判断有多确定：亲眼见过、亲手算过、本来就熟才 sure；"
                                  "看了一条消息、搜了一次、说法不一 → think_so 或 unsure；不要把没把握的事说成定论。"
                                  "社交闲聊不用填")},
    "interest": {"type": "string", "enum": ["low", "medium", "high"], "description": "你对这个话题的兴趣"},
    "willingness_to_learn": {"type": "string", "enum": ["low", "medium", "high"],
                             "description": "你现在想不想花力气学/查这个话题"},
    "reply_style": {"type": "string", "enum": ["简短表达", "正常回复", "长回复"],
                    "description": "篇幅兜底；优先听 target_length"},
    "content": {"type": "string", "description": "可选，只放必须一字不差发出的东西：代码、运行结果/报错原文、链接。普通的话不要放这里（会由你的嘴来说）"},
    "attach_emoji": {"type": "string", "description": "可选：再发一张表情包，写想表达的情绪或画面，例如“开心”“委屈捂脸”"},
    "after_reply": {"type": "string", "enum": ["continue", "wait"],
                    "description": "发完之后：wait（默认）结束本轮或按 wait_seconds 稍后再看；continue 继续思考和调用工具"},
    "wait_seconds": {"type": "integer", "description": "可选：after_reply=wait 时过多少秒再看一眼"},
}, ["chat_anlyze", "dialogue_act", "personal_knowledge"])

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
    "画一张新梗图直接发到这个聊天（10 秒防抖，每天不限）。群里轻松、有具体画面感、大家在接梗，"
    "或有人提到画图/表情包时，可以主动考虑；不用等到明确要求，也不必证明比文字更好。\n"
    "画过的图会存进你的表情包库，之后可以用 send_meme 复用；新梗、旧图不合适时才画新的。\n"
    "普通感叹、知识问答、严肃事、只是提到“图”“图书馆”不画。why 写清接什么梗；工具会核查是否值得画。"),
    {"chat": CHAT, "concept": {"type": "string"},
     "why": {"type": "string", "description": "为什么非画不可：有人明确要图，还是画面本身是笑点/信息"},
     "mood": {"type": "string", "description": "可选：这张图表达的心情/状态，如 开心、无语、累、馋、摆烂；方便以后按心情复用"},
     "self_portrait": {"type": "boolean", "description": "只有画面主体是你自己/大肥鱼时才 true；画别的主题 false，不要硬加设定图"}},
    ["concept"])
SEND_IMAGE = _fn("send_image", (
    "把本地已有的一张图再发一次到指定聊天，不用重新画。"
    "path 用 draw_meme 返回的 path；不填 path / msg_id 就发最近生成的那张图。"
    "只允许 data/media 下的图片。不要转别人的私聊照片到群里。"),
    {"chat": CHAT, "path": {"type": "string", "description": "可选：图片路径（draw_meme 返回的 path）"},
     "msg_id": {"type": "string", "description": "可选：某条图片消息的 msg_id"},
     "caption": {"type": "string", "description": "可选：一句配文"}}, ["chat"])
SEND_MEME = _fn("send_meme", (
    "从你画过的表情包库里翻一张旧图发出去（不重新生成）。不填 id 就按 mood/query 或当前聊天挑一张；"
    "适合偶尔表达心情、接梗，不用每轮都发，也别连续刷同一张。\n"
    "想画新画面用 draw_meme；想发别人发来的表情/图片用 send_image。"), {
    "chat": CHAT,
    "id": {"type": "integer", "description": "可选：表情包编号（看状态里的表情包库）"},
    "mood": {"type": "string", "description": "可选：想表达的心情/状态，如 开心、无语、累、馋、摆烂"},
    "query": {"type": "string", "description": "可选：画面/梗的关键词，例如 瘫在键盘前、吃饭、被塞进箱子"},
    "caption": {"type": "string", "description": "可选：一句配文；大多数时候不配"}}, ["chat"])

NOTE_TODO = _fn("note_todo", (
    "把你自己决定要做的意图记下来（一次性的任务、长期规矩、条件性打算）。写“我打算…”，不要复述对方原话。"
    "chat=在哪个聊天做（不填=当前聊天，跨聊天也行）；做完用 done_todo。"), {
    "text": {"type": "string", "description": "你自己的打算，一句话"},
    "chat": CHAT,
    "kind": {"type": "string", "enum": ["one_shot", "temporary", "long_term", "conditional"],
             "description": "一次性 / 临时 / 长期规矩 / 条件性"},
    "trigger": {"type": "string", "enum": ["manual", "time", "event", "session", "proactive"],
                "description": "手动 / 到点 / 事件 / 打开会话 / 主动"},
    "condition": {"type": "string", "description": "可选：结构化条件，如 {\"person\":\"XY\",\"contains\":\"…\"}"},
    "due": {"type": "string", "description": "可选：30秒 / 5分钟 / 2小时 / 明天 或具体时间"},
    "until": {"type": "string", "description": "可选：有效期，今天 / 这周 / 7天 / 一直"},
    "priority": {"type": "number", "description": "1–5，默认 3"},
    "person": {"type": "string", "description": "可选：目标人物（名字或 wxid）"}}, ["text"])
DONE_TODO = _fn("done_todo", "完成一件自己的打算（open_threads 里的意图），并留下一条 Episode。",
                {"id": {"type": "integer"}, "how": {"type": "string"}}, ["id"])
NOTE_KNOWLEDGE = _fn("note_knowledge", (
    "把你自己在这次交流里接触/学到的一个概念记到个人知识里（不是模型的全知）。"
    "familiarity：unknown / heard_of / partial / familiar / expert / misunderstood；写清你理解到哪、来源是谁、兴趣和把握。"
    "下次按这个水平说话，不要突然变专家。"), {
    "topic": {"type": "string", "description": "概念/话题名"},
    "familiarity": {"type": "string", "enum": ["unknown", "heard_of", "partial", "familiar", "expert",
                                               "misunderstood"]},
    "understanding": {"type": "string", "description": "你现在理解到什么程度（可以很浅）"},
    "source": {"type": "string", "description": "从哪学的/谁解释的；http 链接也行"},
    "source_msg": {"type": "string", "description": "可选：别人解释这个概念的那条消息 msg_id（不能是问题/寒暄）"},
    "domain": {"type": "string", "description": "领域，可选"},
    "interest": {"type": "number", "description": "0–1，你对它有多感兴趣"},
    "confidence": {"type": "number", "description": "0–1，你对自己理解的把握"}}, ["topic"])
POSTPONE_TODO = _fn("postpone_todo", "把一件打算推迟一会儿再做（重新考虑）。",
                    {"id": {"type": "integer"}, "seconds": {"type": "number"},
                     "why": {"type": "string"}}, ["id", "seconds"])
CANCEL_TODO = _fn("cancel_todo", "取消一件打算（不做了、已经不需要了）。",
                  {"id": {"type": "integer"}, "why": {"type": "string"}}, ["id"])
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
    "creative": {"tools": ["draw_meme", "send_meme"], "about": "画梗图、翻旧表情包", "words": "画 图 梗图 表情包 p图 画面 表情 贴图"},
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
                                                WEB_LOOKUP, PYTHON, PIP, PY_RESET, DRAW, SEND_IMAGE, SEND_MEME,
                                                NOTE_TODO, DONE_TODO,
                                                POSTPONE_TODO, CANCEL_TODO, NOTE_KNOWLEDGE, TELL_OWNER, RECALL,
                                                DISCOVER]}
    CORE = ["reply", "wait", "chat_history", "recall", "note_todo", "done_todo", "postpone_todo", "cancel_todo",
            "note_knowledge", "send_image", "tell_owner", "discover_tools"]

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
            names |= {"draw_meme", "send_meme"}
        return names

    def specs(self, all_tools: bool = False) -> list[dict]:
        """Core tools + whatever this session opened with discover_tools (progressive disclosure)."""
        allowed = self.allowed()
        shown = list(self.CORE) + (["web_search"] if "web_search" in allowed else [])
        if "draw_meme" in allowed:
            shown.append("draw_meme")       # don't make drawing wait behind a capability switch
        if "send_meme" in allowed:
            shown.append("send_meme")       # reusing a drawing is just as immediate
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

    async def draw_meme(self, concept: str, why: str = "", self_portrait: bool = False, mood: str = "",
                        chat: str = ""):
        from ..tools import draw
        key = self._key(chat)
        state = draw.status(self.store, cfg=self.cfg)
        if state != "ready":
            reason = {"daily_limit": "今天的张数用完了",
                      "retry_delay": "刚画过/刚失败，等几秒再试",
                      "busy": "正在画上一张",
                      "cooldown": f"冷却 {self.cfg.agent.draw_cooldown_minutes} 分钟"}.get(state, state)
            return {"error": f"现在不能画（{reason}）"}
        if not await draw.necessary(self.loop.llm, str(concept), str(why), self.store.recent(key, 8)):
            return {"error": "现在没必要画：文字/表情更合适，或先确认对方真的想要图"}
        job = draw.reserve(self.store, self.cfg)
        if job is None:
            return {"error": "现在不能画（刚好有别的画图任务/冷却中）"}
        try:
            path = await asyncio.wait_for(draw.generate(self.cfg, str(concept)[:180], bool(self_portrait)), 300)
        except Exception as error:
            draw.finish(self.store, job, False)
            return {"error": f"没画出来：{type(error).__name__}: {error}"[:300]}
        draw.finish(self.store, job, True)
        try:
            meme = self.loop.memory.remember_meme(path, str(concept)[:600], str(mood or ""), bool(self_portrait))
        except Exception as error:
            log.info("meme library skipped: %s", error)
            meme = 0
        sent = await self.loop.send_image(key, str(path))
        return {"result": sent, "path": str(path), "meme": meme,
                "hint": "以后想复用就用 send_meme(id=…)，不用重画"}

    async def send_meme(self, chat: str, id: int = 0, mood: str = "", query: str = "", caption: str = ""):
        """Send a picture from the meme library; never draw a new one here."""
        from pathlib import Path
        key = self._key(chat)
        memory = getattr(self.loop, "memory", None)
        if memory is None:
            return {"error": "表情包库没打开"}
        explicit = int(id or 0)
        if explicit:
            meme = memory.meme(explicit)
            if meme is None:
                return {"error": f"库里没有 #{explicit}", "memes": memory.memes(8)}
        else:
            explicit_cue = bool(str(mood or "").strip() or str(query or "").strip())
            cue = " ".join(x for x in (str(mood or ""), str(query or "")) if x).strip()
            if not cue:
                recent = " ".join(m.text for m in self.store.recent(key, 6) if m.text)
                cue = " ".join(x for x in (memory.mood_tags(), recent) if x).strip()
            candidates = memory.meme_candidates(cue, 8)
            if not candidates and cue:
                # Nothing of my own fits: stickers other people sent are mine to reuse too.
                sticker = await self._send_sticker(key, cue, str(caption or ""))
                if sticker:
                    return sticker
            if not candidates and not explicit_cue:
                candidates = memory.meme_candidates("", 8)   # nothing matches: just drop one old one
            if not candidates:
                available = memory.memes(8)
                return {"error": "库里没有合适的表情包；想发新画面就 draw_meme",
                        "memes": [{"id": m["id"], "mood": m["mood"], "concept": m["concept"][:120]}
                                  for m in available]}
            meme = candidates[0]
        try:
            image = Path(meme["path"]).resolve(strict=True)
        except (OSError, RuntimeError):
            return {"error": "这张图的文件不见了"}
        root = (self.cfg.data_dir / "media").resolve()
        try:
            image.relative_to(root)
        except ValueError:
            return {"error": "这张图不在 data/media 里"}
        if not image.is_file():
            return {"error": "这张图的文件不见了"}
        sent = await self.loop.send_image(key, str(image), str(caption or ""))
        if sent == "sent":
            memory.use_meme(meme["id"])
        return {"result": sent, "id": meme["id"], "mood": meme["mood"],
                "concept": meme["concept"][:160], "path": str(image)}

    async def _send_sticker(self, key, cue: str, caption: str = "") -> dict | None:
        """A collected sticker (received in some chat, described by vision) that fits the cue,
        not one I sent in the last few hours."""
        from . import emoji
        recent = getattr(self.loop, "sticker_sent", {})
        now = time.time()
        for _ in range(3):
            found = emoji.pick(self.store, self.cfg.data_dir / "media", cue)
            if not found:
                return None
            path, description = found
            if now - recent.get(path, 0) > 6 * 3600:
                break
        else:
            return None
        sent = await self.loop.send_image(key, path, caption)
        if sent in ("sent", "preview"):
            recent[path] = now
            self.loop.sticker_sent = recent
        return {"result": sent, "kind": "收藏的表情", "description": description[:120], "path": path}

    async def send_image(self, chat: str, path: str = "", msg_id: str = "", caption: str = ""):
        """Forward an existing picture (a generated image or a message's media) to a chat."""
        from pathlib import Path
        key = self._key(chat)
        root = (self.cfg.data_dir / "media").resolve()
        image = None
        if path:
            try:
                image = Path(path).resolve(strict=True)
            except (OSError, RuntimeError):
                image = None
        if image is None and msg_id:
            found = None
            for other in [key, *[c for c in self.store.chats() if c != key]]:
                found = next((m for m in self.store.recent(other, 400)
                              if m.msg_id == str(msg_id) and m.media), None)
                if found:
                    break
            if found:
                image = Path(found.media)
        if image is None and not path and not msg_id:
            generated = sorted((self.cfg.data_dir / "media").glob("generated_*.png"),
                               key=lambda p: p.stat().st_mtime, reverse=True)
            image = generated[0] if generated else None
        if image is None:
            return {"error": "找不到这张图：给 draw_meme 返回的 path，或图片消息的 msg_id"}
        try:
            image = image.resolve(strict=True)
            image.relative_to(root)
        except (OSError, RuntimeError, ValueError):
            return {"error": "只能发 data/media 里的图片"}
        if not image.is_file():
            return {"error": "图片文件不存在"}
        sent = await self.loop.send_image(key, str(image), str(caption or ""))
        return {"result": sent, "path": str(image)}

    def _stream(self):
        return getattr(self.hub, "stream", None)

    async def note_todo(self, text: str, chat: str = "", kind: str = "one_shot",
                        trigger: str = "manual", condition: str = "", due: str = "",
                        until: str = "", priority: float = 3, person: str = ""):
        """The model accepted a request or made its own plan: persist the intention, not the request text."""
        stream = self._stream()
        if not stream or not str(text).strip():
            return {"error": "记不了"}
        source_key = self.loop.current or ("", "")
        target_key = self._key(chat) if chat else (
            source_key if source_key not in (None, ("focus", "main")) else ("", ""))
        if chat and not target_key:
            return {"error": f"没有这个聊天编号：{chat}"}
        recent = [m for m in self.store.recent(source_key, 20) if not m.outgoing] if source_key else []
        source = recent[-1] if recent else None
        if not person and target_key and not target_key[1].endswith("@chatroom"):
            person = target_key[1]
        due_ts = self._when(due) if due else None
        if due_ts and trigger == "manual":
            trigger = "time"
        rule_id = stream.intend(
            str(text), title=self._title(target_key) if target_key and target_key[1] else "自己",
            source_key=source_key,
            source_person=source.sender_id if source else "",
            source_name=source.sender_name if source else "",
            source_msg=source.msg_id if source else "",
            target_key=target_key, target_person=str(person or ""), kind=kind, trigger=trigger,
            condition=str(condition or ""), priority=float(priority or 3),
            due_ts=due_ts, until_ts=self._when(until) if until else None)
        if not rule_id:
            return {"error": "这条打算是空的"}
        return {"result": "记下了", "id": rule_id, "kind": kind, "trigger": trigger,
                "target": self.loop.ids.of(target_key) if target_key and target_key[1] else ""}

    async def done_todo(self, id: int, how: str = ""):
        stream = self._stream()
        try:
            tid = int(id)
        except (TypeError, ValueError):
            return {"error": "没有这件事"}
        intention = stream.get(tid) if stream else None
        ok = bool(stream) and stream.complete(tid, str(how or ""))
        if ok and intention and getattr(self.loop, "mind", None):
            self.loop.mind.add_episode(f"我办完了：{intention['text']}",
                                       chat=intention.get("title") or "自己")
            self.loop.mind.save()
        return {"result": "办完了"} if ok else {"error": "没有这件事"}

    async def note_knowledge(self, topic: str, familiarity: str = "partial", understanding: str = "",
                             source: str = "", domain: str = "", interest=None, confidence=None,
                             source_msg: str = ""):
        if source_msg:
            source = (source + f"（消息 {source_msg}）").strip()
        topic = self.loop.memory.note_knowledge(
            topic, familiarity=familiarity, understanding=understanding, source=source,
            domain=domain, interest=interest, confidence=confidence)
        return {"result": "记下了", "topic": topic} if topic else {"error": "要记哪个概念"}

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

    @staticmethod
    def _when(value: str) -> float | None:
        text = str(value or "").strip()
        if not text or text in ("一直", "永远", "forever"):
            return None
        now = time.time()
        local = time.localtime(now)
        if text == "今天":
            return time.mktime((local.tm_year, local.tm_mon, local.tm_mday, 23, 59, 59, 0, 0, -1))
        if text == "明天":
            return time.mktime((local.tm_year, local.tm_mon, local.tm_mday + 1, 9, 0, 0, 0, 0, -1))
        if text == "这周":
            return now + 7 * 86400
        for suffix, scale in (("秒", 1), ("分钟", 60), ("小时", 3600), ("天", 86400)):
            if text.endswith(suffix):
                try:
                    return now + float(text[:-len(suffix)]) * scale
                except ValueError:
                    return None
        try:
            hours, minutes = (int(x) for x in text.split(":"))
            when = time.mktime((local.tm_year, local.tm_mon, local.tm_mday,
                                hours, minutes, 0, 0, 0, -1))
            return when if when > now else when + 86400
        except (ValueError, OverflowError):
            return None

    async def postpone_todo(self, id: int, seconds: float = 600, why: str = ""):
        stream = self._stream()
        try:
            tid = int(id)
        except (TypeError, ValueError):
            return {"error": "没有这件事"}
        due = stream.postpone(tid, seconds, str(why or "")) if stream else None
        if not due:
            return {"error": "没有这件事"}
        return {"result": f"推迟到 {time.strftime('%H:%M', time.localtime(due))}", "id": tid}

    async def cancel_todo(self, id: int, why: str = ""):
        stream = self._stream()
        try:
            tid = int(id)
        except (TypeError, ValueError):
            return {"error": "没有这件事"}
        ok = bool(stream) and stream.cancel(tid, str(why or ""))
        return {"result": "取消了", "id": tid} if ok else {"error": "没有这件事"}
