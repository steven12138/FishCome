import asyncio

from twin.agent import Agent
from twin.channels.web import Web
from twin.config import Config
from twin.events import Message
from twin.hub import Hub
from twin.memory.store import Store
from twin.web import Dashboard


class Model:
    name = "fake"

    async def complete(self, system, prompt):
        return "好"


async def test_dashboard_state_reads_messages_previews_and_turns(tmp_path):
    cfg = Config(tmp_path, {})
    cfg.agent.dry_run = True
    store = Store(tmp_path / "messages.sqlite3")
    hub = Hub(Agent(cfg, store, Model()), [Web()])
    store.add(Message("web", "sandbox", "1", "peer", "对方", "你好", ts=100))
    store.preview(Message("web", "sandbox", "p1", "owner", "我", "你好呀",
                          outgoing=True, by_agent=True, ts=101))
    store.turn(("web", "sandbox"), "1", "answer", "preview", True,
               strength=4, tone="playful", cue="接一句", turn_id="t1")
    store.trace("t1", ("web", "sandbox"), "decide_response",
                {"raw": "{\"tone\":\"playful\"}", "reasoning": ""})
    dashboard = Dashboard(cfg, hub, asyncio.get_running_loop(),
                          tmp_path / "messages.sqlite3", port=0)
    try:
        state = dashboard.state("web", "sandbox")
        assert state["selected"] == {"channel": "web", "chat": "sandbox"}
        assert [(item["text"], item["preview"]) for item in state["messages"]] == [
            ("你好", False), ("你好呀", True)]
        turn = state["turns"][-1]
        assert (turn["action"], turn["strength"], turn["tone"], turn["cue"], turn["turn_id"]) == (
            "answer", 4, "playful", "接一句", "t1")
        trace = dashboard.trace("t1", "web", "sandbox")
        assert [stage["stage"] for stage in trace["stages"]] == ["decide_response"]
        assert dashboard.trace("", "web", "sandbox")["turn_id"] == "t1"
        assert state["dry_run"] is True
    finally:
        dashboard.stop()
        store.db.close()


async def test_web_channel_returns_a_local_receipt_and_hub_previews(tmp_path):
    cfg = Config(tmp_path, {})
    cfg.agent.dry_run = True
    store = Store(tmp_path / "messages.sqlite3")
    web = Web()
    hub = Hub(Agent(cfg, store, Model()), [web])
    target = Message("web", "sandbox", "1", "peer", "对方", "你好")
    await hub.deliver(target, "先预览一句")
    previews = store.preview_history(("web", "sandbox"), 5)
    assert [message.text for message in previews] == ["先预览一句"]
    assert previews[0].by_agent and previews[0].outgoing

    cfg.agent.dry_run = False
    receipt = await web.send(target, "真的发")
    assert receipt.outgoing and receipt.by_agent and receipt.text == "真的发"
    store.db.close()
