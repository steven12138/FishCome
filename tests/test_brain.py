"""/api/brain: an outside brain (MaiBot) sees messages and sends through Twin's rules."""
import time

import httpx
import pytest

from twin.agent import Agent
from twin.config import Config
from twin.events import Message
from twin.hub import Hub
from twin.memory.store import Store
from twin.openai_api import Bridge


class Channel:
    name = "wechat"

    def __init__(self):
        self.sent = []

    def allows(self, chat_id):
        return chat_id in {"g@chatroom", "peer"}

    async def send(self, target, text, by_agent=True):
        self.sent.append((target.chat_id, text))
        return Message("wechat", target.chat_id, f"s{len(self.sent)}", "me", "鱼", text, outgoing=True,
                       by_agent=by_agent, ts=time.time(), is_group=target.is_group)


class NoLLM:
    name = "none"

    async def complete(self, system, prompt):
        raise AssertionError("Twin's own agent must stay out of routed chats")


@pytest.fixture
async def env(tmp_path):
    cfg = Config(tmp_path, {})
    cfg.brain.engine = "maibot"
    cfg.brain.chats = ["wechat:g@chatroom"]
    cfg.agent.dry_run = False
    store = Store(tmp_path / "t.sqlite")
    channel = Channel()
    hub = Hub(Agent(cfg, store, NoLLM()), [channel])
    transport = httpx.ASGITransport(app=Bridge(cfg, store, hub).app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8768",
                                 headers={"x-twin-brain-token": hub.brain.token}) as client:
        yield client, hub, store, channel
    await hub.close()
    store.db.close()


def group(msg_id, who, text, ts, **kw):
    return Message("wechat", "g@chatroom", msg_id, who, who, text, ts=ts, is_group=True, chat_title="群", **kw)


async def test_routed_group_goes_to_the_brain_not_the_agent(env):
    client, hub, store, channel = env
    now = time.time()
    hub.receive(group("1", "chi", "", now - 5, kind="sticker"))
    hub.receive(group("2", "何同学", "这是猫娘吗", now - 4))
    assert hub.sessions == {}                      # Twin's agent never started a turn
    events = [e for e in hub.brain.timeline if e["type"] == "message"]
    assert [e["payload"]["rendered"] for e in events] == ["[表情]", "这是猫娘吗"]
    replay = (await client.get("/api/brain/timeline")).json()["events"]
    assert len(replay) == 2


async def test_unrouted_chat_keeps_the_old_path(env):
    client, hub, store, channel = env
    assert hub.brain.routes(("wechat", "g@chatroom")) and not hub.brain.routes(("wechat", "peer"))


async def test_send_rechecks_for_newer_messages(env):
    client, hub, store, channel = env
    now = time.time()
    for m in (group("1", "烧鱼君", "那这个呢", now - 6), group("2", "何同学", "我换头像了", now - 3)):
        hub.receive(m)
    stale = await client.post("/api/brain/send", json={"chat": "g@chatroom", "text": "好看", "seen": "1"})
    assert stale.status_code == 409 and [m["msg_id"] for m in stale.json()["newer"]] == ["2"]
    assert channel.sent == []
    ok = await client.post("/api/brain/send", json={"chat": "g@chatroom", "text": "新头像好看", "seen": "2",
                                                    "reply_to": "2"})
    assert ok.status_code == 200 and ok.json()["status"] == "sent"
    assert channel.sent == [("g@chatroom", "新头像好看")]
    # The channel's echo of our own send is not replayed to the brain as news.
    echo = store.recent(("wechat", "g@chatroom"), 1)[0]
    hub.receive(echo)
    assert sum(e["type"] == "message" for e in hub.brain.timeline) == 2


async def test_preview_mode_and_takeover_are_respected(env):
    client, hub, store, channel = env
    now = time.time()
    hub.receive(group("1", "chi", "喵", now - 2))
    hub.agent.cfg.agent.dry_run = True
    r = await client.post("/api/brain/send", json={"chat": "g@chatroom", "text": "喵喵", "seen": "1"})
    assert r.json()["status"] == "preview" and channel.sent == []
    assert [p.text for p in store.preview_history(("wechat", "g@chatroom"), 5)] == ["喵喵"]
    hub.owner_typing(("wechat", "g@chatroom"))
    r = await client.post("/api/brain/send", json={"chat": "g@chatroom", "text": "还在吗"})
    assert r.status_code == 423 and "接管" in r.json()["reason"]


async def test_owner_message_reaches_brain_and_pauses_sending(env):
    client, hub, store, channel = env
    hub.receive(group("9", "me", "我来说", time.time(), outgoing=True))
    assert hub.brain.timeline[-1]["payload"]["owner_wrote"] is True
    r = await client.post("/api/brain/send", json={"chat": "g@chatroom", "text": "嗯"})
    assert r.status_code == 423


async def test_history_search_and_around(env):
    client, hub, store, channel = env
    now = time.time()
    for i, text in enumerate(["今天吃啥", "黄尚禹: 发了张图", "这个图是什么", "你看看聊天记录"]):
        hub.receive(group(str(i), "何同学", text, now - 10 + i))
    found = (await client.get("/api/brain/history", params={"chat": "g@chatroom", "q": "图"})).json()
    assert [m["msg_id"] for m in found["messages"]] == ["1", "2"]
    around = (await client.get("/api/brain/history", params={"chat": "g@chatroom", "around": "2",
                                                             "limit": 2})).json()
    assert [m["msg_id"] for m in around["messages"]] == ["1", "2", "3"]


async def test_brain_endpoints_need_the_token(env):
    client, hub, store, channel = env
    r = await client.get("/api/brain/status", headers={"x-twin-brain-token": "nope"})
    assert r.status_code == 401
