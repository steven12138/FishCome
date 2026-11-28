"""Idle exploration shares the model and tool loop with local conversation."""

import asyncio
import json
import logging
import random
from dataclasses import asdict
from datetime import date, datetime, time as daytime
from uuid import uuid4

from .agent import Agent
from .tools.runner import explore

log = logging.getLogger(__name__)

CHOOSE_TOPIC = """趁没有聊天等着回复，看看正在关注的话题和之前记下的问题。只从 topics 中挑一个现在值得查的公开话题。
优先能跟进一个未解决的问题、有明确出处，或者值得核对的进展。人名、私事和聊天原话只用于判断相关性，不能拿去搜索。
有值得查的就输出 {"index":0,"reason":"一句话说明为什么"}，否则输出 {"index":null}。"""


class Interests:
    def __init__(self, agent: Agent):
        self.agent = agent
        self.cfg = agent.cfg.exploration

    def next_topic(self) -> str:
        topics = self.agent.topics()
        if not topics:
            raise ValueError("Add a topic in exploration.interests")
        return min(topics, key=lambda t: self.agent.store.last_visit(t))

    async def visit(self, topic: str | None = None, llm=None):
        topic = topic or self.next_topic()
        store = self.agent.store
        previous = store.finding(topic)
        store.begin_visit(topic)
        found = await explore(llm or self.agent.llm, self.cfg, topic, previous, trace=lambda name: log.info("tool=%s", name))
        if found:
            store.save_finding(topic, asdict(found))
        return found

    async def think(self, idle):
        """Select and investigate a public topic before there is another message."""
        agent, store = self.agent, self.agent.store
        topics = sorted(agent.topics(), key=store.last_visit)[:8]
        stream = getattr(getattr(agent, "hub", None), "stream", None)
        turn = uuid4().hex
        key = ("life", "self")
        store.trace(turn, key, "turn_start", {"life": "research", "reason": "空下来，想想有什么值得查"})
        outcome, summary = "silent", "这次没有值得查的问题"
        try:
            planner_input = {"topics": topics, "recent": stream.context() if stream else {}}
            raw = await asyncio.wait_for(agent.llm.complete(CHOOSE_TOPIC, json.dumps(planner_input, ensure_ascii=False)), 20)
            choice = json.loads(raw[raw.index("{"):raw.rindex("}") + 1]).get("index")
            if type(choice) is int and 0 <= choice < len(topics) and idle():
                topic = topics[choice]
                store.trace(turn, key, "tool", {"name": "browse", "topic": topic})
                found = await asyncio.wait_for(self.visit(topic), 55)
                if found:
                    outcome, summary = "complete", f"查了「{topic}」：{found.quote[:120]}"
                    store.trace(turn, key, "tool_result", {"tool": "browse", **asdict(found)})
                    if stream:
                        stream.note("did", "", summary)
                else:
                    summary = f"查了「{topic}」，这次没找到可引用的资料"
        except (RuntimeError, OSError, TimeoutError, ValueError, AttributeError) as error:
            outcome, summary = "error", f"这次主动查资料失败（{type(error).__name__}）"
        finally:
            store.trace(turn, key, "turn_end", {"status": outcome, "action": "research", "summary": summary})

    async def heartbeat(self, idle):
        def interval():
            return max(1, 60 * self.cfg.interval_minutes) * random.uniform(.8, 1.2)

        await asyncio.sleep(3 if self.cfg.heartbeat and self.cfg.contextual_heartbeat else interval())
        while True:
            midnight = datetime.combine(date.today(), daytime.min).timestamp()
            count = self.agent.store.visits_since(midnight)
            if self.cfg.heartbeat and idle() and self.agent.topics() and count < self.cfg.daily_limit:
                try:
                    if self.cfg.contextual_heartbeat:
                        if self.agent.cfg.agent.web_access:
                            await self.think(idle)
                    else:
                        await self.visit()
                except Exception as exc:
                    log.warning("Exploration failed (%s)", type(exc).__name__)
            await asyncio.sleep(interval())
