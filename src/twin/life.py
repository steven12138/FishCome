"""The agent's own day: what it is doing right now, chosen by itself.

A person is not a message queue. They sleep, eat, work on research, play a
game, wander around the web, and every so often pick up the phone. `Life`
keeps one current activity and, when it runs out, asks the model what to do
next given the time of day, the owner's usual hours, what it has been doing,
its interests and how many chats are waiting. The activity shapes behaviour:

* when to suspend unsolicited browsing and conversation starters;
* "browse" actually goes on the web about one of its interests.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from dataclasses import dataclass, field
from uuid import uuid4

log = logging.getLogger(__name__)

ACTIVITIES: dict[str, dict] = {
    "sleep":    {"label": "睡觉"},
    "eat":      {"label": "吃饭"},
    "research": {"label": "做科研/写代码"},
    "game":     {"label": "打游戏"},
    "browse":   {"label": "上网看感兴趣的东西"},
    "phone":    {"label": "刷手机、看消息"},
    "out":      {"label": "出门/在路上"},
}

CHOOSE = """你在替主人过日子：决定接下来这段时间在做什么，像这个人真实的一天。
可选 activity：sleep 睡觉、eat 吃饭、research 做科研/写代码、game 打游戏、browse 上网看感兴趣的东西、phone 刷手机看消息、out 出门/在路上。
参考：现在的本地时间、主人平时哪些小时在发消息（active_hours，其余时间多半在睡或忙）、刚做过什么（别一直重复同一件）、有几个会话在等回复、兴趣。
mind_recent 是你这会儿脑子里的事（刚在哪些聊天里聊了什么）：正聊得热闹就别突然去睡或出门，刚答应别人的事就先别跑开。
sleep 只暂停主动上网和主动发起聊天，收到消息始终由会话处理。用活跃时段作参考，不据此推断主人真的睡了。
只输出 JSON：{"activity":"phone","minutes":20,"note":"一句话说在干嘛，比如“在烤红薯顺便看手机”"}，minutes 取 20 到 240。"""


@dataclass
class Activity:
    kind: str
    started: float
    until: float
    note: str = ""
    turn_id: str = ""

    @property
    def label(self) -> str:
        return ACTIVITIES[self.kind]["label"]


@dataclass
class Life:
    hub: object
    current: Activity | None = None
    history: list[dict] = field(default_factory=list)
    task: asyncio.Task | None = None
    closed: bool = False

    # -- what the rest of the agent asks ---------------------------------
    @property
    def resting(self) -> bool:
        return bool(self.current and self.current.kind == "sleep" and self.current.until > time.time())

    def describe(self) -> dict:
        a = self.current
        if a is None:
            return {}
        return {"activity": a.label, "note": a.note,
                "since": time.strftime("%H:%M", time.localtime(a.started)),
                "until": time.strftime("%H:%M", time.localtime(a.until))}

    def snapshot(self) -> dict:
        return {"now": {**self.describe(), "kind": self.current.kind if self.current else None},
                "history": self.history[-20:]}

    # -- memory of the day (survives restarts) --------------------------------
    def restore(self):
        """Rebuild today's activities from saved life traces, so a restart does not forget it slept."""
        if self.history:
            return
        import re as _re
        rows = self.hub.agent.store.db.execute(
            "SELECT ts, payload FROM traces WHERE channel='life' AND stage='turn_end' AND ts > ? ORDER BY ts",
            (time.time() - 86400,)).fetchall()
        for ts, payload in rows:
            try:
                data = json.loads(payload)
            except (TypeError, json.JSONDecodeError):
                continue
            kind = data.get("action")
            if kind not in ACTIVITIES:
                continue
            minutes = data.get("minutes")
            if minutes is None:
                found = _re.search(r"(\d+) 分钟", data.get("summary", ""))
                minutes = int(found.group(1)) if found else 30
            self.history.append({"kind": kind, "label": ACTIVITIES[kind]["label"], "note": "",
                                 "start": ts, "minutes": int(minutes)})

    def slept_minutes(self, hours: float = 18) -> int:
        """Minutes actually spent asleep in the last `hours` (overlapping activities don't double count)."""
        now = time.time()
        since = now - hours * 3600
        spans = sorted((h["start"], min(now, h["start"] + 60 * h["minutes"]))
                       for h in self.history if h["kind"] == "sleep" and h["start"] + 60 * h["minutes"] > since)
        total, cursor = 0.0, since
        for start, end in spans:
            start = max(start, cursor)
            if end > start:
                total += end - start
                cursor = end
        return int(total / 60)

    # -- choosing --------------------------------------------------------
    async def choose(self) -> Activity:
        self.restore()
        now = time.time()
        mind = getattr(self.hub, "mind", None)
        presence = mind.presence.describe() if mind else {}
        recent = [h["kind"] for h in self.history[-6:]]
        prompt = {
            "local_time": time.strftime("%Y-%m-%d %H:%M %a", time.localtime(now)),
            "active_hours": presence.get("active_hours", []),
            "level_now": round(mind.presence.level(now), 2) if mind else None,
            "recent": recent,
            "waiting_chats": len(mind.queue) if mind else 0,
            "slept_minutes_last_18h": self.slept_minutes(),
            "interests": self.hub.agent.topics()[:8],
            # The same train of thought the chats use: mid-conversation people don't wander off to sleep.
            "mind_recent": (stream.recent(1500) if (stream := getattr(self.hub, "stream", None)) else []),
        }
        kind, minutes, note = None, 30, ""
        store = self.hub.agent.store
        turn = uuid4().hex
        store.trace(turn, ("life", "self"), "turn_start", {"life": "choose", "reason": "上一件事做完了，想想接下来干嘛"})
        llm = TracedLLM(self.hub.agent.llm, store, turn, label="选下一件事")
        try:
            raw = await asyncio.wait_for(llm.complete(CHOOSE, json.dumps(prompt, ensure_ascii=False)), 30)
            raw = raw.strip().removeprefix("```json").removesuffix("```").strip()
            data = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
            if data.get("activity") in ACTIVITIES:
                kind = data["activity"]
                minutes = max(20, min(120 if data["activity"] == "sleep" else 240, int(data.get("minutes", 30))))
                note = str(data.get("note", ""))[:60]
        except Exception as error:  # model hiccup: fall back to a plain rule
            log.warning("life: choosing activity failed (%s)", type(error).__name__)
        hour = time.localtime(now).tm_hour
        if kind == "sleep" and self.slept_minutes() >= 9 * 60 and 10 <= hour:
            # Already slept a full night: people get up eventually.
            kind, minutes, note = "phone", 30, "睡够了，起来刷会儿手机"
        if kind is None:
            level = mind.presence.level(now) if mind else 1.0
            kind = "sleep" if level < 0.2 else random.choice(["phone", "research", "browse", "game", "eat"])
            minutes = 90 if kind == "sleep" else random.randint(10, 45)
        activity = Activity(kind, now, now + 60 * minutes, note)
        store.trace(turn, ("life", "self"), "turn_end", {"status": "complete", "action": kind, "minutes": minutes,
                                                         "summary": f"{ACTIVITIES[kind]['label']} {minutes} 分钟：{note}"})
        activity.turn_id = turn
        stream = getattr(self.hub, "stream", None)
        if stream:
            stream.note("did", "", f"{ACTIVITIES[kind]['label']} {minutes} 分钟：{note}")
        self.history.append({"kind": kind, "label": activity.label, "note": note,
                             "start": now, "minutes": minutes})
        del self.history[:-100]
        log.info("life: now %s for %s min (%s)", activity.label, minutes, note)
        return activity

    async def run(self):
        while not self.closed:
            self.current = await self.choose()
            initiative = getattr(self.hub, "initiative", None)
            if self.current.kind == "browse":
                finding = await self._browse()
                if finding and initiative:
                    await initiative.consider("刚上网看到个东西", finding)
            elif self.current.kind == "phone" and initiative:
                await initiative.consider("刚拿起手机")
            await asyncio.sleep(max(30.0, self.current.until - time.time()))

    async def _browse(self):
        topics = self.hub.agent.topics()
        if not topics or not self.hub.agent.cfg.agent.web_access:
            return None
        # Browsing costs a dozen model calls: at most every 45 minutes and a few times a day.
        cfg = self.hub.agent.cfg.exploration
        store = self.hub.agent.store
        now = time.time()
        recent = [h for h in self.history if h.get("browsed") and now - h["start"] < 86400]
        if (recent and now - recent[-1]["start"] < 45 * 60) or len(recent) >= cfg.daily_limit:
            log.info("life: browsing skipped (cost limit)")
            return None
        if self.history:
            self.history[-1]["browsed"] = True
        from dataclasses import asdict

        from .interests import Interests
        store = self.hub.agent.store
        topic = random.choice(topics[:6])
        turn = uuid4().hex
        store.trace(turn, ("life", "self"), "turn_start", {"life": "browse", "reason": f"上网看看：{topic}"})
        agent = self.hub.agent
        from .tools import deepseek_search
        if deepseek_search.available(agent.cfg):
            question = f"最近关于「{topic}」有什么新消息或好玩的东西？挑一两件具体的说，给出处。"
            try:
                searched = await deepseek_search.web_search(agent.cfg, question)
            except Exception as error:
                searched = None
                store.trace(turn, ("life", "self"), "tool_result", {"error": str(error)[:300]})
            if searched and searched["sources"]:
                store.trace(turn, ("life", "self"), "tool_result", {"tool": "deepseek_web_search",
                                                                    "query": question, **searched})
                top = searched["sources"][0]
                finding = {"source": top["url"], "quote": searched["answer"][:300],
                           "next_question": "", "title": top["title"],
                           "sources": [x["url"] for x in searched["sources"][:4]]}
                store.save_finding(topic, finding)
                store.trace(turn, ("life", "self"), "turn_end", {"status": "complete", "action": "browse",
                                                                 "summary": f"看到：{searched['answer'][:80]}"})
                return finding
        try:
            found = await asyncio.wait_for(
                Interests(agent).visit(topic, llm=TracedLLM(agent.llm, store, turn, label="上网")), 300)
            store.trace(turn, ("life", "self"), "turn_end", {
                "status": "complete", "action": "browse",
                "summary": f"看到：{found.quote[:80]}" if found else "没找到值得记的"})
            return asdict(found) if found else None
        except Exception as error:
            log.warning("life: browsing failed (%s)", type(error).__name__)
            store.trace(turn, ("life", "self"), "turn_end", {"status": "error", "action": "browse",
                                                             "summary": f"出错 {type(error).__name__}"})
            return None

    def start(self):
        if self.task is None or self.task.done():
            self.task = asyncio.get_running_loop().create_task(self.run())
        return self.task

    async def close(self):
        self.closed = True
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


class TracedLLM:
    """Wraps the model so every call made by the agent's own loop is kept as a raw trace."""

    def __init__(self, llm, store, turn_id: str, key=("life", "self"), label: str = ""):
        self.llm, self.store, self.turn_id, self.key, self.label = llm, store, turn_id, key, label
        self.name = getattr(llm, "name", "?")
        self.last_reasoning = ""

    async def complete(self, system: str, prompt: str) -> str:
        started = time.time()
        try:
            out = await self.llm.complete(system, prompt)
        except Exception as error:
            self.store.trace(self.turn_id, self.key, "llm_call", {
                "label": self.label, "system": system, "prompt": prompt,
                "error": f"{type(error).__name__}: {error}"[:500]})
            raise
        self.last_reasoning = getattr(self.llm, "last_reasoning", "") or ""
        self.store.trace(self.turn_id, self.key, "llm_call", {
            "label": self.label, "system": system, "prompt": prompt, "raw": out,
            "reasoning": self.last_reasoning, "seconds": round(time.time() - started, 1)})
        return out
