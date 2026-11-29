"""Pictures from the agent follow the same rules as text: dry-run makes a preview, approval sends."""
import asyncio
import json
import time
import httpx
import pytest

from twin.agent import Agent
from twin.config import Config
from twin.events import Message
from twin.hub import Hub
from twin.memory.store import Store
from twin.openai_api import Bridge
from twin.takeover import TakeoverGate
from twin.tools import draw


class PictureChannel:
    name = "wechat"
    allowed = {"peer"}
    titles = {"peer": "小P"}

    def __init__(self):
        self.sent, self.images = [], []

    def allows(self, chat_id):
        return chat_id in self.allowed

    async def send(self, target, text, by_agent=True):
        self.sent.append(text)
        return Message("wechat", target.chat_id, f"s{len(self.sent)}", "owner", "我", text, outgoing=True,
                       by_agent=by_agent)

    async def send_image(self, target, path, by_agent=True, caption=""):
        self.images.append((target.chat_id, str(path), by_agent, caption))
        return Message("wechat", target.chat_id, f"i{len(self.images)}", "owner", "我", caption, outgoing=True,
                       by_agent=by_agent, kind="image", media=str(path))


class Silent:
    name = "silent"

    async def complete(self, system, prompt):
        return ""


@pytest.fixture
async def env(tmp_path):
    cfg = Config(tmp_path, {})
    store = Store(tmp_path / "t.sqlite")
    channel = PictureChannel()
    hub = Hub(Agent(cfg, store, Silent()), [channel], gate=TakeoverGate(hold_seconds=5))
    transport = httpx.ASGITransport(app=Bridge(cfg, store, hub).app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8766") as client:
        yield client, hub, store, channel
    await hub.close()
    store.db.close()


async def test_agent_picture_is_previewed_then_sent_on_approval(env, tmp_path):
    client, hub, store, channel = env
    target = Message("wechat", "peer", "1", "peer", "小P", "看看猫", chat_title="小P")
    store.add(target)
    picture = tmp_path / "cat.jpg"
    picture.write_bytes(b"\xff\xd8\xff\xe0 fake")
    assert hub.is_preview("wechat", "peer")            # dry_run is on by default
    await hub.deliver_image(target, str(picture), caption="一只猫")
    assert channel.images == []
    previews = store.preview_history(("wechat", "peer"), 10)
    assert len(previews) == 1 and previews[0].kind == "image" and previews[0].media == str(picture)
    with pytest.raises(ValueError):                     # a picture cannot be "edited" into text
        await hub.send_preview(("wechat", "peer"), previews[0].msg_id, "改成文字")
    receipt = await hub.send_preview(("wechat", "peer"), previews[0].msg_id)
    assert channel.images == [("peer", str(picture), True, "一只猫")] and receipt.kind == "image"
    assert store.preview_history(("wechat", "peer"), 10) == []


async def test_owner_sends_a_picture_from_the_console(env, tmp_path):
    client, hub, store, channel = env
    store.add(Message("wechat", "peer", "1", "peer", "小P", "图呢", chat_title="小P"))
    picture = tmp_path / "a.png"
    picture.write_bytes(b"\x89PNG fake")
    r = await client.post("/api/send_image", json={"channel": "wechat", "chat": "peer", "path": str(picture)})
    assert r.status_code == 200, r.text
    assert channel.images == [("peer", str(picture), False, "")]
    r = await client.post("/api/send_image", json={"channel": "wechat", "chat": "nobody", "path": str(picture)})
    assert r.status_code >= 400


async def test_group_drawing_respects_cooldown_and_uses_image_preview(env, tmp_path, monkeypatch):
    client, hub, store, channel = env
    hub.agent.cfg.agent.draw_memes = True
    hub.agent.cfg.groups.mode = "relevant"
    hub.agent.cfg.rhythm = {"quiet": 0, "active": 0, "latency": 0, "max_latency": 0, "cap": 0}
    group = "fish@chatroom"
    key = ("wechat", group)
    channel.allowed.add(group)
    calls = []
    picture = hub.agent.cfg.data_dir / "media" / f"generated_{'1' * 32}.png"
    picture.parent.mkdir(parents=True)
    picture.write_bytes(b"\x89PNG\r\n\x1a\n")

    async def generate(cfg, concept):
        calls.append(concept)
        return picture

    class Model:
        async def complete(self, system, prompt):
            scene = json.loads(prompt)
            action = "draw" if scene.get("drawing_available") else "listen"
            return json.dumps({"action": action, "topic": "计算器猫", "cue": "画一只按住等号的猫"}, ensure_ascii=False)

    monkeypatch.setattr(draw, "generate", generate)
    hub.agent.llm = Model()
    for i in range(2):
        hub.receive(Message(*key, str(i), "peer", "群友", "求一张计算器被猫占领的图", ts=time.time(), is_group=True))
        await hub.drain()
    assert calls == ["画一只按住等号的猫"] and not channel.images
    assert store.preview_history(key, 5)[0].media == str(picture)
    assert draw.status(store) == "cooldown"
    response = await client.get(f"/api/media/{picture.name}")
    assert response.status_code == 200 and response.headers["content-type"] == "image/png"


@pytest.mark.parametrize("fits", [True, False])
async def test_picture_pending_during_new_chat_is_rechecked(env, tmp_path, monkeypatch, fits):
    _, hub, store, channel = env
    cfg = hub.agent.cfg
    cfg.agent.draw_memes, cfg.agent.dry_run = True, False
    cfg.groups.mode = "relevant"
    cfg.rhythm = {"quiet": 0, "active": 0, "latency": 0, "max_latency": 0, "cap": 0}
    group = "fish@chatroom"
    key = ("wechat", group)
    channel.allowed.add(group)
    ready, finish = asyncio.Event(), asyncio.Event()
    checked = []

    async def generate(cfg, concept):
        ready.set()
        await finish.wait()
        return tmp_path / "fake.png"

    class Model:
        async def complete(self, system, prompt):
            data = json.loads(prompt)
            if "picture" in data:
                checked.extend(m["text"] for m in data["since"])
                return json.dumps({"send": fits})
            action = "draw" if data.get("drawing_available") else "listen"
            return json.dumps({"action": action, "cue": "画一只计算器猫"}, ensure_ascii=False)

    monkeypatch.setattr(draw, "generate", generate)
    hub.agent.llm = Model()
    hub.receive(Message(*key, "1", "a", "甲", "画一只计算器猫", ts=time.time(), is_group=True))
    await asyncio.wait_for(ready.wait(), 2)
    update = "这猫成财务总监了哈哈" if fits else "换个话题，明天几点下课"
    hub.receive(Message(*key, "2", "b", "乙", update, ts=time.time(), is_group=True))
    finish.set()
    await hub.drain()
    assert checked == [update]
    assert len(channel.images) == int(fits)
    assert bool([m for m in store.recent(key, 10) if m.outgoing]) is fits


def test_cancelled_generation_does_not_use_the_full_cooldown(env):
    _, _, store, _ = env
    job = draw.reserve(store)
    assert job is not None and draw.status(store) == "busy"
    draw.finish(store, job, generated=False)
    assert draw.status(store, now=job + 10) == "retry_delay"
    assert draw.status(store, now=job + draw.RETRY_DELAY + 1) == "ready"


async def test_clear_image_request_calls_the_drawing_tool_or_reports_real_state(env, tmp_path, monkeypatch):
    _, hub, store, channel = env
    cfg = hub.agent.cfg
    cfg.agent.draw_memes = True
    cfg.groups.mode = "relevant"
    cfg.rhythm = {"quiet": 0, "active": 0, "latency": 0, "max_latency": 0, "cap": 0}
    group = "fish@chatroom"
    key = ("wechat", group)
    channel.allowed.add(group)
    calls = []

    async def generate(config, concept):
        calls.append(concept)
        return tmp_path / "fake.png"

    monkeypatch.setattr(draw, "generate", generate)
    for i in range(2):
        hub.receive(Message(*key, str(i), "a", "群友", "你图片呢 画图去 linux企鹅", ts=time.time(), is_group=True))
        await hub.drain()
    assert calls == ["linux企鹅"]
    previews = store.preview_history(key, 5)
    assert [m.kind for m in previews] == ["image", "text"]
    assert previews[-1].text == "画图还在冷却，这会儿发不了"
