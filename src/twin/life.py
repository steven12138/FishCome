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
from datetime import datetime, timezone
from uuid import uuid4
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)
BJ = ZoneInfo("Asia/Shanghai")


def _bj(ts: float) -> str:
    return datetime.fromtimestamp(ts, BJ).strftime("%H:%M")

ACTIVITIES: dict[str, dict] = {
    "sleep":    {"label": "睡觉"},
    "rest":     {"label": "闭眼休息"},
    "eat":      {"label": "吃饭"},
    "research": {"label": "做科研/写代码"},
    "game":     {"label": "打游戏"},
    "browse":   {"label": "上网看感兴趣的东西"},
    "phone":    {"label": "刷手机、看消息"},
    "out":      {"label": "出门/在路上"},
}

CHOOSE = """You live the owner's day for them: decide what you are doing for the next stretch of time, the way this person's real day goes.
Activities: sleep, eat, research (research / writing code), game, browse (browse the web for things you are interested in), phone (scroll the phone, read messages), out (out / on the way somewhere).

Picture a real person at this hour who has spent the day so far the way `today` shows, and ask what they are most likely doing now, not what they ought to do. Research comes in blocks of an hour or three with breaks in between; meals come at mealtimes and are not skipped for long; after a long stretch of one thing people get up and eat, scroll, play, go out, or zone out; evenings lean to games and browsing. `today` is what you actually did (hours per activity, the stretch you are in, when you last ate): weigh it. Finishing a chat does not mean going "back" to anything; just pick what fits now.
`mind_recent` is what is on your mind (which chats, what was said, what you promised): in the middle of a lively conversation do not suddenly go out or to sleep; something you just promised comes first.
Sleep only pauses browsing and starting conversations on your own; incoming messages are always handled. `active_hours` hints at the owner's rhythm; it is not proof that they are asleep.
Give your choice with the `choose_activity` tool: minutes from 20 to 240; note is one short natural line in Chinese saying what you are doing (e.g. “在烤红薯顺便看手机”), since it shows up in chats."""
NEVER_SLEEPS = """
You do not sleep: do not choose sleep or say you are sleepy or going to bed. Choose rest for a short break (eyes closed, zoning out: no browsing or starting chats, messages still answered). Otherwise pick from eat / research / game / browse / phone / out, and stay awake even when tired."""


def _tool(kinds: list[str]) -> list[dict]:
    return [{"type": "function", "function": {
        "name": "choose_activity", "description": "What I am doing for the next stretch of time.",
        "parameters": {"type": "object", "properties": {
            "activity": {"type": "string", "enum": kinds},
            "minutes": {"type": "integer", "description": "20 to 240"},
            "note": {"type": "string", "description": "one short natural line in Chinese: what I am doing"}},
            "required": ["activity", "minutes", "note"]}}}]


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
    # The day and the chats are one person: chatting interrupts what it was doing, and a
    # conversation that goes quiet sends it back to deciding what to do next.
    chatting_with: str = ""
    chatting_since: float = 0.0
    chatting_last: float = 0.0
    poke: asyncio.Event | None = None
    last_partner: str = ""

    # -- what the rest of the agent asks ---------------------------------
    @property
    def sleeping(self) -> bool:
        return bool(self.current and self.current.kind == "sleep" and self.current.until > time.time())

    @property
    def resting(self) -> bool:
        if not self.current or self.current.until <= time.time():
            return False
        if getattr(self.hub.agent.cfg.agent, "never_sleeps", False):
            return self.current.kind == "rest"
        return self.current.kind in {"sleep", "rest"}

    def describe(self) -> dict:
        a = self.current
        if a is None:
            return {}
        out = {"activity": a.label, "note": a.note,
               "since": _bj(a.started), "until": _bj(a.until)}
        if self.chatting and a.kind != "phone":
            out["activity"] = f"{a.label}（被消息叫起来，正在和「{self.chatting_with}」聊）"
        elif self.chatting:
            out["note"] = f"正在和「{self.chatting_with}」聊"
        return out

    @property
    def chatting(self) -> bool:
        return bool(self.chatting_with) and time.time() - self.chatting_last < 6 * 60

    def engaged(self, who: str):
        """The main loop just talked with someone: the phone is in my hand now."""
        now = time.time()
        if not self.chatting:
            self.chatting_since = now
            if self.current and self.current.kind not in ("phone",):
                stream = getattr(self.hub, "stream", None)
                if stream:
                    stream.note("did", "", f"本来在{self.current.label}，被「{who}」的消息叫起来看手机")
        self.chatting_with, self.chatting_last = who, now

    def quiet(self):
        """The conversation went quiet: if it pulled me away for a while, decide what to do now."""
        if not self.chatting_with or self.chatting:
            return
        long_talk = self.chatting_last - self.chatting_since > 10 * 60
        self.last_partner, self.chatting_with = self.chatting_with, ""
        if long_talk and self.poke is not None:
            self.poke.set()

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
            note = str(data.get("summary", "")).partition("：")[2]
            self.history.append({"kind": kind, "label": ACTIVITIES[kind]["label"], "note": note,
                                 "start": ts, "minutes": int(minutes), "turn_id": data.get("turn_id", "")})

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
    def today(self, hours: float = 12) -> dict:
        """The day so far as facts the chooser can weigh: hours per activity (an activity ends when
        the next one starts, not when it was planned to), the stretch I'm in, when I last ate."""
        now = time.time()
        since = now - hours * 3600
        spans = []
        for i, h in enumerate(self.history):
            end = min(h["start"] + 60 * h["minutes"], now,
                      self.history[i + 1]["start"] if i + 1 < len(self.history) else now)
            if end > since:
                spans.append((h["kind"], max(h["start"], since), end))
        totals = {kind: 0.0 for kind in ACTIVITIES}
        for kind, start, end in spans:
            totals[kind] += (end - start) / 3600
        out = {f"hours_last_{int(hours)}h": {ACTIVITIES[k]["label"]: round(v, 1) for k, v in totals.items()}}
        if spans:
            kind, start = spans[-1][0], spans[-1][1]
            for k, s0, _ in reversed(spans[:-1]):
                if k != kind:
                    break
                start = s0
            out["current_stretch"] = (f"{ACTIVITIES[kind]['label']}，从 {_bj(start)} 起已经 "
                                      f"{(now - start) / 3600:.1f} 小时（中间被消息叫起来不算断）")
        # a meal cut off within minutes (something else chosen right away) wasn't eaten
        meals = [start for kind, start, end in spans if kind == "eat" and end - start >= 10 * 60]
        out["last_meal"] = (f"{(now - meals[-1]) / 3600:.1f} 小时前（{_bj(meals[-1])}）"
                            if meals else f"过去 {int(hours)} 小时没好好吃过")
        return out

    @staticmethod
    def _not_my_day(lines: list[str]) -> list[str]:
        """mind_recent without my own activity log ("做科研/写代码 60 分钟：…", "本来在…被叫起来"):
        that log is `today`; read back as "what's on my mind" it kept me doing the same thing."""
        labels = tuple(f"{a['label']} " for a in ACTIVITIES.values())
        return [line for line in lines
                if not (line.split("：", 1)[-1].startswith(labels) or "本来在" in line.split("：", 1)[-1])]

    async def choose(self) -> Activity:
        self.restore()
        now = time.time()
        never = bool(getattr(self.hub.agent.cfg.agent, "never_sleeps", False))
        mind = getattr(self.hub, "mind", None)
        presence = mind.presence.describe() if mind else {}
        prompt = {
            "local_time": datetime.now(BJ).strftime("%Y-%m-%d %H:%M %a"),
            "timezone": "Asia/Shanghai（北京时间；按这个安排你的一天）",
            "active_hours": presence.get("active_hours", []),
            "active_hours_note": "active_hours 是机器本地小时，只作参考；你的作息按北京时间。",
            "level_now": round(mind.presence.level(now), 2) if mind else None,
            "today": self.today(),
            "waiting_chats": len(mind.queue) if mind else 0,
            "slept_minutes_last_18h": self.slept_minutes(),
            "never_sleeps": never,
            "interests": self.hub.agent.topics()[:8],
            # The same train of thought the chats use: mid-conversation people don't wander off to sleep.
            "mind_recent": self._not_my_day(stream.recent(1500)) if (stream := getattr(self.hub, "stream", None)) else [],
            "just_chatted": (f"刚和「{self.last_partner}」聊完一阵" if self.last_partner else ""),
        }
        kind, minutes, note = None, 30, ""
        store = self.hub.agent.store
        turn = uuid4().hex
        store.trace(turn, ("life", "self"), "turn_start", {"life": "choose", "reason": "上一件事做完了，想想接下来干嘛"})
        system = CHOOSE + (NEVER_SLEEPS if never else "")
        kinds = [k for k in ACTIVITIES if k != ("sleep" if never else "rest")]
        try:
            data = await self._ask(store, turn, system, json.dumps(prompt, ensure_ascii=False), kinds)
            if data.get("activity") in kinds:
                kind = data["activity"]
                cap = 60 if kind == "rest" else 120 if kind == "sleep" else 240
                minutes = max(20, min(cap, int(data.get("minutes", 30))))
                note = str(data.get("note", ""))[:60]
        except Exception as error:  # model hiccup: fall back to a plain rule
            log.warning("life: choosing activity failed (%s)", type(error).__name__)
        if never and kind == "sleep":
            kind, minutes, note = "rest", 20, "闭眼休息一下"
        hour = datetime.now(BJ).hour
        if kind == "sleep" and self.slept_minutes() >= 9 * 60 and 10 <= hour:
            # Already slept a full night: people get up eventually.
            kind, minutes, note = "phone", 30, "睡够了，起来刷会儿手机"
        if kind is None:
            if never:
                kind = random.choice(["phone", "research", "browse", "game", "eat", "rest"])
                minutes = random.randint(10, 30) if kind == "rest" else random.randint(10, 45)
            else:
                level = mind.presence.level(now) if mind else 1.0
                kind = "sleep" if level < 0.2 else random.choice(["phone", "research", "browse", "game", "eat", "rest"])
                minutes = (90 if kind == "sleep" else 20 if kind == "rest" else random.randint(10, 45))
        if never and any(word in note for word in ("困", "睡", "晚安")):
            note = "闭眼休息一下" if kind == "rest" else "不睡，继续刷手机/做别的"
        self.last_partner = ""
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

    async def _ask(self, store, turn: str, system: str, material: str, kinds: list[str]) -> dict:
        """The choice through a tool (a backend without tools: the JSON it writes). Kept as a life
        trace like every call of the agent's own loop."""
        from .llm.usage import doing
        llm = self.hub.agent.llm
        started, raw, data = time.time(), "", {}
        try:
            with doing("选下一件事"):
                if hasattr(llm, "chat"):
                    message = await asyncio.wait_for(llm.chat(
                        [{"role": "system", "content": system}, {"role": "user", "content": material}], _tool(kinds)), 30)
                    raw = message.get("content") or ""
                    for call in message.get("tool_calls") or []:
                        if call["function"].get("name") == "choose_activity":
                            raw = call["function"].get("arguments") or "{}"
                            break
                else:
                    raw = await asyncio.wait_for(llm.complete(
                        system + '\nNo tools here: output only JSON {"activity": ..., "minutes": ..., "note": ...}.',
                        material), 30)
            clean = raw.strip().removeprefix("```json").removesuffix("```").strip()
            data = json.loads(clean[clean.find("{"):clean.rfind("}") + 1])
            return data if isinstance(data, dict) else {}
        finally:
            store.trace(turn, ("life", "self"), "llm_call", {
                "label": "选下一件事", "system": system, "prompt": material, "raw": raw,
                "reasoning": getattr(llm, "last_reasoning", "") or "", "seconds": round(time.time() - started, 1)})

    def resume(self) -> Activity | None:
        """After a restart: the activity that was still going on, instead of choosing anew (every
        reload used to start a new activity, so the day was full of one-minute stretches)."""
        self.restore()
        if not self.history:
            return None
        last = self.history[-1]
        until = last["start"] + 60 * last["minutes"]
        if until - time.time() < 60:
            return None
        return Activity(last["kind"], last["start"], until, last.get("note", ""))

    async def run(self):
        self.poke = asyncio.Event()
        resumed = self.resume()
        while not self.closed:
            self.poke.clear()
            self.current, resumed = (resumed or await self.choose()), None
            focus = getattr(self.hub, "focus", None)
            if focus is not None and hasattr(focus, "activity_changed"):
                focus.activity_changed(self.current)
            initiative = getattr(self.hub, "initiative", None)
            if focus is not None and hasattr(focus, "leisure"):
                # One loop: free time becomes a thought there (read, look around, maybe share).
                # A free moment that became a thought already offers who to share with.
                if not focus.leisure(self.current) and self.current.kind == "phone" and initiative:
                    await initiative.consider("刚拿起手机")
            elif self.current.kind == "browse":
                finding = await self._browse()
                if finding and initiative:
                    await initiative.consider("刚上网看到个东西", finding)
            elif self.current.kind == "phone" and initiative:
                await initiative.consider("刚拿起手机")
            try:   # a long chat that just ended cuts the activity short: time to pick the next thing
                await asyncio.wait_for(self.poke.wait(), max(30.0, self.current.until - time.time()))
            except asyncio.TimeoutError:
                pass
            else:
                spent = int((time.time() - self.current.started) / 60)
                self.history[-1]["minutes"] = max(1, spent) if self.history else spent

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
