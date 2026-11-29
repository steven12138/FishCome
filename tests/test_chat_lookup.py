import json
import time
from unittest.mock import AsyncMock

import pytest

from twin.agent import Agent
from twin.config import Config
from twin.events import Message
from twin.group import evaluate
from twin.lookup import Lookup
from twin.memory.store import Store


@pytest.fixture
def agent(tmp_path):
    cfg = Config(tmp_path, {})
    cfg.wechat.instance = "sandbox:agent"
    cfg.agent.natural_replies = True
    store = Store(cfg.data_dir / "messages.sqlite3")
    from twin.llm import EchoLLM

    twin = Agent(cfg, store, EchoLLM())
    yield twin
    store.db.close()


def msg(text, *, quote="", group=False):
    return Message("wechat", "room" if group else "peer", "23", "peer", "对方", text,
                   quote=quote, is_group=group)


async def test_model_focus_prefix_is_normalized(agent, monkeypatch):
    agent.cfg.agent.web_access = True
    monkeypatch.setattr(agent.llm, "complete", AsyncMock(return_value=json.dumps({"options": [
        {"action": "research", "focus": "消息id 23", "strength": "5", "cue": "核实项目发布声明"},
    ]})))
    decision = await agent.decide(agent.observe([msg("你去网上搜搜")], False), False)
    assert (decision.action, decision.focus, decision.cue) == ("research", "23", "核实项目发布声明")


async def test_linked_technical_claim_is_verified_without_being_asked(agent, monkeypatch):
    agent.cfg.agent.web_access = True
    url = "https://example.com/project"
    scene = agent.observe([msg("现在压缩到30w以内了", quote=f"对方: {url}")], False)
    decision = await agent.decide(scene, False)
    assert decision.action == "research" and scene.data["source_url"] == url
    lookup = AsyncMock(return_value={"sources": [{"url": url, "title": "项目说明"}]})
    monkeypatch.setattr(Lookup, "run", lookup)
    monkeypatch.setattr(agent.llm, "complete", AsyncMock(return_value="项目说明写的是约30万行代码"))
    lines = await agent.express(scene, decision)
    assert any(url in line for line in lines)
    assert url in lookup.call_args.args[-1]["query"]


async def test_private_conversation_prefers_a_short_reply_but_allows_goodbye(agent, monkeypatch):
    def scene(text):
        return agent.observe([msg(text)], False)

    monkeypatch.setattr(agent.llm, "complete", AsyncMock(return_value=json.dumps({"options": [
        {"action": "listen", "focus": "23", "strength": 4},
        {"action": "ack", "focus": "23", "strength": 2},
    ]})))
    assert (await agent.decide(scene("我刚跑了一遍终于过了"), False)).action == "ack"
    assert (await agent.decide(scene("晚安"), False)).action == "listen"


def test_group_continuation_from_same_peer_can_wake(agent):
    agent.cfg.groups.mode = "relevant"
    agent.cfg.groups.threshold = 8
    incoming = msg("刚才又跑了一次，旧版也出现了同样的报错", group=True)
    history = [Message("wechat", "room", "21", "peer", "对方", "我去试一下", ts=time.time() - 20, is_group=True),
               Message("wechat", "room", "22", "me", "我", "顺便跑下旧版（", ts=time.time() - 10,
                       outgoing=True, by_agent=True, is_group=True)]
    verdict = evaluate(incoming, history, agent.cfg)
    assert verdict.wake and verdict.features["ongoing"]


async def test_wechat_python_tool_uses_local_runner(agent, monkeypatch):
    from twin.tools import python

    agent.cfg.agent.python_tools = True
    runner = AsyncMock(return_value="391\n")
    monkeypatch.setattr(python, "evaluate", runner)
    monkeypatch.setattr(agent.llm, "complete", AsyncMock(side_effect=[
        '{"lookups":[{"tool":"python","code":"print(17*23)"}]}', "391",
    ]))
    scene = agent.observe([msg("用 py 算一下 17×23")], False)
    assert await agent.express(scene, await agent.decide(scene, False)) == ["391"]
    runner.assert_awaited_once_with("print(17*23)")
