import asyncio

import pytest

from twin.events import Message
from twin.takeover import TakeoverGate


def message(i=1, text="在吗"):
    return Message("wechat", "peer", str(i), "peer", "对方", text, ts=1000)


async def test_gate_decision_and_timeout():
    gate = TakeoverGate(hold_seconds=0.2)
    gate.watch()
    task = asyncio.create_task(gate.offer(message(), "小P"))
    await asyncio.sleep(0)
    pending = gate.snapshot()["pending"]
    assert len(pending) == 1 and pending[0]["title"] == "小P"
    assert gate.decide(pending[0]["id"], "takeover")
    assert await task == "takeover"
    assert gate.snapshot()["pending"] == []
    assert not gate.decide("missing", "agent")

    gate = TakeoverGate(hold_seconds=0.05)
    gate.watch()
    assert await gate.offer(message(2), "小P") == "agent"
    assert gate.history[-1]["by"] == "timeout"


async def test_gate_rejects_unknown_action():
    gate = TakeoverGate(hold_seconds=0.2)
    gate.watch()
    task = asyncio.create_task(gate.offer(message(), "小P"))
    await asyncio.sleep(0)
    pending_id = gate.snapshot()["pending"][0]["id"]
    with pytest.raises(ValueError):
        gate.decide(pending_id, "explode")
    assert gate.decide(pending_id, "ignore")
    assert await task == "ignore"


async def test_gate_passes_through_when_nobody_watches():
    gate = TakeoverGate(hold_seconds=5)
    assert await gate.offer(message(), "小P") == "agent"
    assert gate.snapshot()["pending"] == []


async def test_same_chat_joins_open_hold():
    gate = TakeoverGate(hold_seconds=1)
    gate.watch()
    first = asyncio.create_task(gate.offer(message(1, "在吗"), "小P"))
    await asyncio.sleep(0)
    second = asyncio.create_task(gate.offer(message(2, "帮个忙"), "小P"))
    await asyncio.sleep(0)
    pending = gate.snapshot()["pending"]
    assert len(pending) == 1 and [m["text"] for m in pending[0]["messages"]] == ["在吗", "帮个忙"]
    assert gate.decide(pending[0]["id"], "ignore")
    assert await first == "ignore" and await second == "ignore"
    assert gate.history[-1]["by"] == "owner"


async def test_hub_gate_does_not_block_other_chats(tmp_path):
    from twin.agent import Agent
    from twin.config import Config
    from twin.hub import Hub
    from twin.memory.store import Store

    class Channel:
        name = "wechat"
        allowed = {"peer", "other"}

        def allows(self, chat_id):
            return chat_id in self.allowed

    class Silent:
        name = "silent"

        async def complete(self, system, prompt):
            return '{"options": []}'

    cfg = Config(tmp_path, {})
    cfg.rhythm = dict(quiet=0, active=0, cap=0, mentioned=0, max_latency=0, max_gap=0, followup=0)
    store = Store(tmp_path / "t.sqlite")
    gate = TakeoverGate(hold_seconds=5)
    gate.watch()
    hub = Hub(Agent(cfg, store, Silent()), [Channel()], gate=gate)
    hub.receive(Message("wechat", "peer", "1", "peer", "对方", "在吗", ts=1000))
    await asyncio.sleep(0)
    assert len(gate.snapshot()["pending"]) == 1 and "peer" not in {k[1] for k in hub.sessions}
    hub.receive(Message("wechat", "other", "2", "o", "别人", "hi", ts=1001))
    await asyncio.sleep(0)
    assert len(gate.snapshot()["pending"]) == 2           # held independently
    pending = {p["chat"]: p["id"] for p in gate.snapshot()["pending"]}
    gate.decide(pending["peer"], "takeover")
    gate.decide(pending["other"], "agent")
    await asyncio.sleep(0.01)
    assert store.muted(("wechat", "peer")) and ("wechat", "peer") not in hub.sessions
    assert ("wechat", "other") in hub.sessions
    hub.resume(("wechat", "peer"))
    assert not store.muted(("wechat", "peer"))
    await hub.close()
    store.db.close()
