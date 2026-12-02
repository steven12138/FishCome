import time
import time
import json
import asyncio

import httpx
import pytest

from twin.agent import Agent
from twin.config import Config
from twin.events import Message
from twin.hub import Hub
from twin.memory.store import Store
from twin.openai_api import Bridge
from twin.takeover import TakeoverGate


class FakeChannel:
    name = "wechat"
    allowed = {"peer"}
    titles = {"peer": "小P"}

    def __init__(self):
        self.sent = []

    def allows(self, chat_id):
        return chat_id in self.allowed

    async def send(self, target, text, by_agent=True):
        self.sent.append((target.chat_id, text, by_agent))
        return Message("wechat", target.chat_id, f"s{len(self.sent)}", "owner", "我", text,
                       outgoing=True, by_agent=by_agent)


class Silent:
    name = "silent"

    async def complete(self, system, prompt):
        return "称呼：小P\n语气：互损"


@pytest.fixture
async def env(tmp_path):
    cfg = Config(tmp_path, {})
    store = Store(tmp_path / "t.sqlite")
    channel = FakeChannel()
    hub = Hub(Agent(cfg, store, Silent()), [channel], gate=TakeoverGate(hold_seconds=5))
    transport = httpx.ASGITransport(app=Bridge(cfg, store, hub).app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8766") as client:
        yield client, hub, store, channel
    await hub.close()
    store.db.close()


async def test_guard_refuses_cross_site_and_rebinding(env):
    client, *_ = env
    r = await client.post("/api/resume", json={"channel": "wechat", "chat": "peer"},
                          headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = await client.get("/api/inbox", headers={"Host": "evil.example"})
    assert r.status_code == 403
    r = await client.post("/config", content=b"dry_run=on", headers={"Referer": "https://evil.example/x"})
    assert r.status_code == 403
    r = await client.post("/api/resume", json={"channel": "wechat", "chat": "peer"},
                          headers={"Origin": "http://localhost:3000"})
    assert r.status_code == 200


async def test_inbox_exposes_channel_connection_error(env):
    client, hub, *_ = env
    hub.channel_errors["wechat"] = "NativeError: sqlcipher failed"
    data = (await client.get("/api/inbox")).json()
    assert data["channels"][0]["name"] == "wechat"
    assert data["channels"][0]["error"] == "NativeError: sqlcipher failed"
    assert data["channels"][0]["ready"] is False


async def test_inbox_watch_preview_and_owner_reply(env):
    client, hub, store, channel = env
    store.add(Message("wechat", "peer", "1", "p", "小P", "在吗", ts=100, chat_title="小P"))
    preview = Message("wechat", "peer", "pv1", "owner", "我", "在的", outgoing=True, by_agent=True)
    store.preview(preview)
    data = (await client.get("/api/inbox")).json()
    assert hub.gate.watched
    row = data["chats"][0]
    assert row["title"] == "小P" and row["previews"][0]["text"] == "在的"

    r = await client.post("/api/preview/send", json={"channel": "wechat", "chat": "peer", "id": "pv1",
                                                     "text": "在 咋了"})
    # Edited before sending: it goes out as the owner's own words and is kept as a correction.
    assert r.json()["ok"] and channel.sent[-1] == ("peer", "在 咋了", False)
    assert r.json()["message"]["by_agent"] is False
    assert store.preview_history(("wechat", "peer"), 5) == []
    fix = store.corrections(("wechat", "peer"))
    assert fix and fix[-1]["draft"] == "在的" and fix[-1]["owner_sent"] == "在 咋了"
    assert fix[-1]["incoming"] == "在吗"
    # Sent unchanged: still the agent's words, no correction recorded.
    store.preview(Message("wechat", "peer", "pv2", "owner", "我", "嗯", outgoing=True, by_agent=True))
    r = await client.post("/api/preview/send", json={"channel": "wechat", "chat": "peer", "id": "pv2"})
    assert channel.sent[-1] == ("peer", "嗯", True) and len(store.corrections(("wechat", "peer"))) == 1

    r = await client.post("/api/reply", json={"channel": "wechat", "chat": "peer", "text": "我自己来"})
    assert r.json()["ok"] and channel.sent[-1] == ("peer", "我自己来", False)
    assert not store.muted(("wechat", "peer"))
    assert 29 < store.owner_paused_until(("wechat", "peer")) - time.time() <= 30
    stored = store.recent(("wechat", "peer"), 10)
    assert any(m.text == "我自己来" and m.outgoing and not m.by_agent for m in stored)

    r = await client.post("/api/resume", json={"channel": "wechat", "chat": "peer"})
    assert r.json()["ok"] and not store.muted(("wechat", "peer"))
    assert not store.owner_paused_until(("wechat", "peer"))

    r = await client.post("/api/preview/send", json={"channel": "wechat", "chat": "peer", "id": "nope"})
    assert r.status_code == 400


async def test_decide_pending_through_api(env):
    client, hub, store, channel = env
    await client.get("/api/inbox")           # a UI is watching
    hub.receive(Message("wechat", "peer", "9", "p", "小P", "帮我看看", ts=200))
    await asyncio.sleep(0)
    pending = (await client.get("/api/inbox")).json()["takeover"]["pending"]
    assert len(pending) == 1
    r = await client.post("/api/takeover/decide", json={"id": pending[0]["id"], "action": "takeover"})
    assert r.json()["ok"]
    await asyncio.sleep(0.01)
    assert store.muted(("wechat", "peer"))


@pytest.mark.parametrize("scope", ["chat", "global"])
@pytest.mark.parametrize("already_prompted", [False, True])
async def test_auto_mode_bypasses_and_releases_takeover_prompt(env, scope, already_prompted):
    from twin.llm import EchoLLM

    client, hub, store, channel = env
    hub.agent.llm = EchoLLM()
    hub.agent.cfg.rhythm = {"quiet": 0, "active": 0, "cap": 0, "latency": 0, "max_latency": 0}
    channel.allowed = {"peer", "preview"}
    store.set_send_mode(("wechat", "preview"), "preview")
    await client.get("/api/inbox")

    def incoming(chat, msg_id):
        hub.receive(Message("wechat", chat, msg_id, chat, chat, "可以回一句吗"))

    if already_prompted:
        incoming("peer", "first")
        await asyncio.sleep(0)
        assert len(hub.gate.snapshot()["pending"]) == 1

    if scope == "chat":
        response = await client.post("/api/send_mode", json={"channel": "wechat", "chat": "peer", "mode": "auto"})
    else:
        response = await client.post("/api/dry_run", json={"dry_run": False})
    assert response.status_code == 200
    assert not hub.gate.snapshot()["pending"]

    # Fresh replies skip the popup while the panel is still watching.
    if not already_prompted:
        incoming("peer", "first")
    incoming("preview", "isolated")
    await asyncio.sleep(0)
    async with asyncio.timeout(1):
        while not channel.sent:
            await asyncio.sleep(0.01)
    assert [chat for chat, _, _ in channel.sent] == ["peer"]
    assert [pending["chat"] for pending in hub.gate.snapshot()["pending"]] == ["preview"]


async def test_remember_writes_relationship_memory(env):
    client, hub, store, channel = env
    store.add(Message("wechat", "peer", "1", "p", "小P", "吃了吗", ts=100))
    r = await client.post("/api/remember", json={"channel": "wechat", "chat": "peer"})
    assert r.json()["impression"].startswith("称呼")
    assert store.impression(("wechat", "peer"))["text"].startswith("称呼")
    chat = (await client.get("/api/chat", params={"channel": "wechat", "chat": "peer"})).json()
    assert chat["impression"]["text"].startswith("称呼") and chat["messages"][0]["text"] == "吃了吗"


async def test_wechat_group_reads_multiple_speakers_as_one_turn(env):
    client, hub, store, channel = env
    room = "123@chatroom"
    channel.allowed = {room}
    hub.agent.cfg.groups.mode = "relevant"
    hub.agent.cfg.groups.threshold = 20  # the legacy gate would reject these lines
    hub.agent.cfg.rhythm = {"active": 0.05, "cap": 0.5}
    batches = []

    class Model:
        name = "test"

        async def complete(self, system, prompt):
            data = json.loads(prompt)
            batches.append([line["text"] for line in data["incoming"]])
            return json.dumps({"topic": "哈基米的谐音", "audience": "others", "action": "listen",
                               "focus": "4", "reason": "两个人正在解释一个梗"})

    hub.agent.llm = Model()
    lines = ["笑死了", "哈基米是猫", "没绷住", "gemini = 哈基米"]
    for i, line in enumerate(lines, start=1):
        sender = "a" if i in (1, 4) else "b"
        hub.receive(Message("wechat", room, str(i), sender, sender, line, is_group=True))
        await asyncio.sleep(0.005)
    await asyncio.wait_for(hub.drain(), 1)
    data = (await client.get("/api/chat", params={"channel": "wechat", "chat": room})).json()
    assert batches == [lines] and not channel.sent
    assert data["group_policy"] == "conversation" and not data["relevance"]
    row, = data["group_contexts"]
    assert row["message_count"] == 4 and row["audience"] == "others" and row["action"] == "listen"


async def test_a_new_group_message_supersedes_a_reply_being_written(env):
    _, hub, _, channel = env
    room = "123@chatroom"
    channel.allowed = {room}
    hub.agent.cfg.groups.mode = "relevant"
    hub.agent.cfg.agent.dry_run = False
    hub.agent.cfg.rhythm = {"active": 0, "cap": 0, "latency": 0}
    drafting = asyncio.Event()
    cancelled = asyncio.Event()
    batches = []

    class Model:
        name = "test"

        async def complete(self, system, prompt):
            data = json.loads(prompt)
            if "followup" in data:
                batches.append([line["id"] for line in data["incoming"]])
                return '{"topic":"会议时间","audience":"group","action":"answer","focus":"1","cue":"确认时间"}'
            if len(batches) == 1:
                drafting.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return "哦 那按晚上七点来"

    hub.agent.llm = Model()
    hub.receive(Message("wechat", room, "1", "a", "甲", "明天六点开会？", is_group=True))
    await asyncio.wait_for(drafting.wait(), 1)
    hub.receive(Message("wechat", room, "2", "b", "乙", "刚改到七点了", is_group=True))
    await asyncio.wait_for(hub.drain(), 1)
    assert cancelled.is_set() and batches == [["1"], ["1", "2"]]
    assert [line for _, line, _ in channel.sent] == ["哦 那按晚上七点来"]


async def test_cors_only_for_loopback_origins(env):
    client, *_ = env
    r = await client.options("/api/reply", headers={"Origin": "http://127.0.0.1:3000",
                                                    "Access-Control-Request-Method": "POST"})
    assert r.status_code == 204 and r.headers["access-control-allow-origin"] == "http://127.0.0.1:3000"
    r = await client.get("/api/status", headers={"Origin": "http://localhost:3000"})
    assert r.headers["access-control-allow-origin"] == "http://localhost:3000"
    r = await client.get("/api/status", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers


async def test_status_turn_and_dry_run_toggle(env, tmp_path):
    client, hub, store, _ = env
    status = (await client.get("/api/status")).json()
    assert status["dry_run"] is True and status["channels"][0]["name"] == "wechat"
    store.trace("t1", ("wechat", "peer"), "turn_start", {"messages": ["在吗"]})
    turn = (await client.get("/api/turn", params={"id": "t1"})).json()
    assert turn["stages"][0]["stage"] == "turn_start" and "触发" in turn["text"]

    r = await client.post("/api/dry_run", json={"dry_run": "no"})
    assert r.status_code == 400
    r = await client.post("/api/dry_run", json={"dry_run": False})
    assert r.json()["dry_run"] is False and hub.agent.cfg.agent.dry_run is False
    assert "dry_run = false" in (tmp_path / "config.toml").read_text()


async def test_wake_dispatches_latest_incoming(env):
    client, hub, store, _ = env
    r = await client.post("/api/wake", json={"channel": "wechat", "chat": "peer"})
    assert r.status_code == 400
    store.add(Message("wechat", "peer", "9", "p", "小P", "人呢", ts=100))
    store.mute(("wechat", "peer"), 10**10)
    r = await client.post("/api/wake", json={"channel": "wechat", "chat": "peer"})
    assert r.json()["message"]["text"] == "人呢"
    assert not store.muted(("wechat", "peer")) and ("wechat", "peer") in hub.sessions


async def test_settings_schema_validate_apply_persist(env, tmp_path):
    client, hub, store, _ = env
    info = (await client.get("/api/settings")).json()
    ids = [s["id"] for s in info["sections"]]
    assert {"agent", "wechat", "groups", "llm", "rhythm"} <= set(ids)
    r = await client.post("/api/settings", json={"settings": {"groups": {"mode": "loud"}}})
    assert r.status_code == 400 and "mentions" in r.json()["error"]
    r = await client.post("/api/settings", json={"settings": {"rhythm": {"quiet": -1}}})
    assert r.status_code == 400
    r = await client.post("/api/settings", json={"settings": {"nope": {"x": 1}}})
    assert r.status_code == 400
    assert not (tmp_path / "config.toml").exists()   # bad input writes nothing

    hub.dispatch(Message("wechat", "peer", "m1", "p", "小P", "hi"))
    r = await client.post("/api/settings", json={"settings": {
        "groups": {"mode": "relevant", "threshold": "3.5"},
        "wechat": {"confirm_seconds": 7, "reply_chats": "A\n\nB"},
        "rhythm": {"quiet": 0.8},
        "llm": {"backend": "echo"},
    }})
    data = r.json()
    assert data["ok"] and "wechat.reply_chats" in data["restart"]
    cfg = hub.agent.cfg
    assert cfg.groups.mode == "relevant" and cfg.groups.threshold == 3.5
    assert cfg.wechat.reply_chats == ["A", "B"] and hub.gate.hold_seconds == 7
    assert hub.sessions[("wechat", "peer")].rhythm.options["quiet"] == 0.8
    assert hub.agent.llm.name == "echo"
    text = (tmp_path / "config.toml").read_text()
    assert 'mode = "relevant"' in text and "quiet = 0.8" in text


async def test_config_page_is_generated_from_schema(env, tmp_path):
    client, hub, *_ = env
    page = (await client.get("/config")).text
    assert 'name="groups.mode"' in page and 'name="wechat.confirm_seconds"' in page
    r = await client.post("/config", content="agent.dry_run=off&groups.threshold=6".encode(),
                          headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 303
    assert hub.agent.cfg.agent.dry_run is False and hub.agent.cfg.groups.threshold == 6
    r = await client.post("/config", content="agent.dry_run=off&agent.dry_run=on".encode(),
                          headers={"content-type": "application/x-www-form-urlencoded"})
    assert hub.agent.cfg.agent.dry_run is True


async def test_corrections_reach_the_scene(env):
    _, hub, store, _ = env
    key = ("wechat", "peer")
    store.add_correction(key, "周末有空吗", "好的呀，周末有空的", "有 咋了")
    incoming = Message("wechat", "peer", "q1", "p", "小P", "明天呢")
    store.add(incoming)
    scene = hub.agent.observe([incoming], True, "t-corr")
    assert scene.data["corrections"] == [{"incoming": "周末有空吗", "draft": "好的呀，周末有空的",
                                          "owner_sent": "有 咋了"}]


async def test_recent_agent_errors_are_reported(env):
    client, _, store, _ = env
    store.trace("t9", ("wechat", "peer"), "error", {"type": "LLMError", "message": "402 Insufficient Balance"})
    status = (await client.get("/api/status")).json()
    assert status["errors"][0]["type"] == "LLMError" and "402" in status["errors"][0]["message"]
    inbox = (await client.get("/api/inbox")).json()
    assert inbox["errors"][0]["chat"] == "peer"


async def test_foreign_bot_lines_are_not_the_owner(env):
    _, hub, store, _ = env
    hub.agent.cfg.agent.foreign_ai_markers = ["喵"]
    hub.receive(Message("wechat", "peer", "b1", "owner", "我", "在的在的喵", outgoing=True))
    hub.receive(Message("wechat", "peer", "b2", "owner", "我", "好好", outgoing=True))
    rows = {m.msg_id: m for m in store.recent(("wechat", "peer"), 5)}
    assert rows["b1"].by_agent and not rows["b2"].by_agent


async def test_old_bot_lines_are_hidden_from_context_and_never_sent(env):
    _, hub, store, _ = env
    hub.agent.cfg.agent.foreign_ai_markers = ["喵"]
    store.add(Message("wechat", "peer", "o1", "owner", "我", "在的在的喵", ts=10, outgoing=True, by_agent=True))
    store.add(Message("wechat", "peer", "o2", "owner", "我", "好好", ts=11, outgoing=True))
    incoming = Message("wechat", "peer", "q9", "p", "小P", "人呢", ts=20)
    store.add(incoming)
    scene = hub.agent.observe([incoming], False, "t-bot")
    assert [h["text"] for h in scene.data["history"]] == ["好好"]

    class Meow:
        name = "meow"
        async def complete(self, system, prompt):
            return "在的喵\n刚看到"
    hub.agent.llm = Meow()
    from twin.agent import Decision
    lines = await hub.agent.express(scene, Decision("ack", "q9", strength=4))
    assert lines == ["刚看到"]


async def test_decision_accepts_renamed_focus_key(env):
    _, hub, store, _ = env
    incoming = Message("wechat", "peer", "46", "p", "小P", "回我一下", ts=100)
    store.add(incoming)
    scene = hub.agent.observe([incoming], False, "t-focus")

    class Renamed:
        name = "r"
        async def complete(self, system, prompt):
            return '{"tone":"neutral","options":[{"action":"ack","focus_id":"46","cue":"在呢","strength":"4"}]}'
    hub.agent.llm = Renamed()
    decision = await hub.agent.decide(scene, followup=False)
    assert decision.action == "ack" and decision.focus == "46" and decision.strength == 4


async def test_engage_wakes_borderline_group_exchange(env):
    _, hub, store, channel = env
    channel.allowed.add("g@chatroom")
    try:
        hub.engage(("wechat", "g@chatroom"), 30)
        hub.receive(Message("wechat", "g@chatroom", "g1", "x", "某人", "今天天气不错", ts=200, is_group=True))
        assert not store.relevance(("wechat", "g@chatroom"))[-1]["wake"]
        store.add(Message("wechat", "g@chatroom", "own", "owner", "我", "下楼看看", ts=205,
                          is_group=True, outgoing=True))
        hub.receive(Message("wechat", "g@chatroom", "g2", "x", "某人", "确实晴了", ts=210, is_group=True))
        rel = store.relevance(("wechat", "g@chatroom"))
        # Woken either as part of the engaged discussion or as a reply to what the owner just said.
        assert rel[-1]["wake"] and ({"主人让我参与这个群的讨论", "在接我刚说的话（可能要解释一下）"} & set(rel[-1]["reasons"]))
    finally:
        channel.allowed.discard("g@chatroom")


async def test_initiative_sends_to_a_close_contact_with_limits(env):
    _, hub, store, channel = env
    for i in range(5):
        store.add(Message("wechat", "peer", f"h{i}", "owner", "我", f"我说的话{i}", ts=1000 + i, outgoing=True))
    store.add(Message("wechat", "peer", "h9", "p", "小P", "好", ts=1010))

    class Share:
        name = "share"
        async def complete(self, system, prompt):
            return '{"send": true, "index": 0, "why": "对方喜欢AI", "lines": ["看这个", "挺好玩的喵", "https://x.example"]}'
    hub.agent.llm = Share()
    hub.agent.cfg.agent.dry_run = False
    hub.agent.cfg.agent.foreign_ai_markers = ["喵"]
    await hub.initiative.consider("刚上网看到个东西", {"quote": "q", "source": "https://x.example"})
    assert [t for c, t, _ in channel.sent] == ["看这个", "https://x.example"]
    await hub.initiative.consider("again")
    assert len(channel.sent) == 2           # one per person per day


async def test_lookup_lets_the_model_search_history_and_other_chats(env):
    _, hub, store, _ = env
    hub.agent.cfg.agent.lookups = True
    store.add(Message("wechat", "peer", "old1", "p", "小P", "上次说的那家火锅店叫海底捞", ts=10))
    store.add(Message("wechat", "other", "x1", "q", "老王", "海底捞周六排队两小时", ts=20, chat_title="老王"))
    incoming = Message("wechat", "peer", "n1", "p", "小P", "那家火锅还去吗", ts=1000)
    store.add(incoming)
    hub.agent.cfg.agent.context_messages = 0
    scene = hub.agent.observe([incoming], False, "t-look")
    calls = []

    class Planner:
        name = "planner"
        async def complete(self, system, prompt):
            calls.append(system[:10])
            data = json.loads(prompt)
            if "可用工具" in system:
                if data.get("looked_up"):
                    return '{"lookups": []}'
                return '{"lookups":[{"tool":"history","query":"火锅店"},{"tool":"other_chat","name":"老王","query":"海底捞"}]}'
            return '{"tone":"neutral","options":[{"action":"answer","focus":"n1","cue":"","strength":4}]}'
    hub.agent.llm = Planner()
    decision = await hub.agent.decide(scene, followup=False)
    found = scene.data["looked_up"]
    assert decision.action == "answer"
    assert any("海底捞" in line for line in found[0]["found"])
    assert any("排队两小时" in line for lines in found[1]["found"].values() for line in lines)


async def test_self_review_can_edit_or_drop_a_draft(env):
    _, hub, store, _ = env
    hub.agent.cfg.agent.self_review = True
    incoming = Message("wechat", "peer", "r1", "p", "小P", "老王最近咋样", ts=100)
    store.add(incoming)
    scene = hub.agent.observe([incoming], False, "t-rev")
    scene.data["looked_up"] = [{"tool": "other_chat", "found": {"老王": ["他说他分手了"]}}]
    from twin.agent import Decision
    replies = iter(['他分手了', '{"verdict":"drop","why":"老王的私事"}',
                    '还行吧', '{"verdict":"edit","lines":["不知道诶 好久没聊了"]}'])

    class Scripted:
        name = "s"
        async def complete(self, system, prompt):
            return next(replies)
    hub.agent.llm = Scripted()
    assert await hub.agent.express(scene, Decision("answer", "r1", strength=4)) == []
    assert await hub.agent.express(scene, Decision("answer", "r1", strength=4)) == ["不知道诶 好久没聊了"]
    stages = [t["stage"] for t in store.traces("t-rev")]
    assert stages.count("self_review") == 2


async def test_web_lookup_prefers_deepseek_search(env, monkeypatch):
    _, hub, store, _ = env
    hub.agent.cfg.agent.web_access = True
    from twin.tools import deepseek_search
    monkeypatch.setattr(deepseek_search, "available", lambda cfg: True)

    async def fake(cfg, query, deep=False, timeout=90):
        return {"answer": "有候选证明，未经同行评议", "sources": [{"title": "t", "url": "https://x", "snippet": "s",
                                                                 "published_at": ""}]}
    monkeypatch.setattr(deepseek_search, "web_search", fake)
    from twin.lookup import Lookup
    incoming = Message("wechat", "peer", "w1", "p", "小P", "黎曼猜想证明了吗", ts=100)
    store.add(incoming)
    scene = hub.agent.observe([incoming], False, "t-web")
    result = await Lookup(hub.agent).run(scene, {"tool": "web", "query": "黎曼猜想 证明"})
    assert result["answer"].startswith("有候选证明") and result["sources"][0]["url"] == "https://x"


async def test_waiting_messages_survive_a_restart(env, tmp_path):
    _, hub, store, channel = env
    channel.attention = True
    m = Message("wechat", "peer", "z1", "p", "小P", "老逆天了", ts=time.time())
    store.add(m)
    store.queue_attention(m, time.time() + 60)
    from twin.agent import Agent
    from twin.hub import Hub
    fresh = Hub(Agent(hub.agent.cfg, store, hub.agent.llm), [channel])
    assert fresh.restore_attention() == 1 and ("wechat", "peer") in fresh.mind.queue
    await fresh.close()
    channel.attention = False


async def test_engage_makes_the_agent_speak_in_the_group(env):
    _, hub, store, channel = env
    channel.allowed.add("g@chatroom")
    hub.agent.cfg.agent.dry_run = False
    store.add(Message("wechat", "g@chatroom", "g0", "x", "等腰三角形", "thu现在有交警抓电动车超速", ts=time.time() - 60,
                      is_group=True, chat_title="预科群"))

    class Joiner:
        name = "j"
        async def complete(self, system, prompt):
            if "参与这个群" in system:
                return '{"lines": ["这么坏", "电动车也测速了"], "why": "接话题"}'
            return '{"verdict":"send"}'
    hub.agent.llm = Joiner()
    try:
        hub.engage(("wechat", "g@chatroom"), 30)
        await asyncio.sleep(0.1)
        await asyncio.gather(*list(hub._tasks), return_exceptions=True)
        assert [t for c, t, _ in channel.sent if c == "g@chatroom"] == ["这么坏", "电动车也测速了"]
    finally:
        channel.allowed.discard("g@chatroom")


async def test_review_sees_the_sources_that_correct_a_previous_reply(env, monkeypatch):
    from twin.agent import Decision
    from twin.lookup import Lookup

    _, hub, store, _ = env
    agent = hub.agent
    agent.cfg.agent.web_access = True
    agent.cfg.agent.self_review = True
    store.add(Message("wechat", "peer", "wrong", "owner", "我", "没发布过", ts=10,
                      outgoing=True, by_agent=True))
    incoming = Message("wechat", "peer", "question", "peer", "小P", "你网上搜搜呢", ts=20)
    scene = agent.observe([incoming], False, "check-research")

    async def lookup(self, scene, question):
        return {"tool": "web", "answer": "作者发布了版本 2",
                "sources": [{"url": "https://project.example/release", "snippet": "版本 2 已发布"}]}

    monkeypatch.setattr(Lookup, "run", lookup)

    class Scripted:
        async def complete(self, system, prompt):
            data = json.loads(prompt)
            if "draft" in data:
                assert data["focus"]["id"] == "question"
                assert data["looked_up"][0]["sources"][0]["snippet"] == "版本 2 已发布"
                return '{"verdict":"send"}'
            assert data["tool_result"] == data["looked_up"][0]
            return "哦我刚看错了 版本 2 已经发了"

    agent.llm = Scripted()
    decision = Decision("research", "question", "核对版本 2", 5)
    assert await agent.express(scene, decision) == [
        "哦我刚看错了 版本 2 已经发了\nhttps://project.example/release"]


async def test_historical_error_stops_live_decision_polling(env):
    client, _, store, _ = env
    key = ("wechat", "peer")
    store.trace("old-error", key, "turn_start", {})
    store.trace("old-error", key, "error", {"type": "NativeError", "message": "已有草稿"})
    trace = (await client.get("/api/turn", params={"id": "old-error"})).json()
    assert [s["stage"] for s in trace["stages"]] == ["turn_start", "error", "turn_end"]


async def test_delivery_failure_closes_turn_and_keeps_draft_in_trace(env):
    from twin.channels.base import DeliveryError
    from twin.llm import EchoLLM

    client, hub, store, channel = env
    hub.agent.llm = EchoLLM()
    hub.agent.cfg.agent.dry_run = False
    hub.agent.cfg.rhythm.update(quiet=0, max_latency=0, max_gap=0)
    attempts = []

    async def blocked(target, text):
        attempts.append(text)
        raise DeliveryError("微信输入框已有草稿，原草稿已保留", code="draft")

    channel.send = blocked
    key = ("wechat", "peer")
    hub.receive(Message(*key, "retry1", "peer", "小P", "在吗"))
    await hub.drain()
    trace = store.traces(store.latest_turn_id(key))
    assert [s["stage"] for s in trace[-2:]] == ["error", "turn_end"]
    assert trace[-2]["payload"]["draft"] == attempts[0]
    assert len(attempts) == 1 and trace[-1]["payload"]["status"] == "blocked"
    assert all(not m.by_agent for m in store.recent(key, 20))


async def test_owner_can_enable_cat_mode_for_one_private_chat(env):
    client, hub, store, _ = env
    key = {"channel": "wechat", "chat": "peer"}
    response = await client.post("/api/cat_mode", json={**key, "enabled": True})
    assert response.json()["enabled"] is True
    assert 590 < response.json()["until"] - time.time() <= 600

    incoming = Message("wechat", "peer", "cat1", "p", "小P", "在吗")
    assert hub.agent.observe([incoming], True).data["cat_mode"]
    other = Message("wechat", "different", "cat2", "p", "小Q", "在吗")
    assert not hub.agent.observe([other], True).data.get("cat_mode")
    end = Message("wechat", "peer", "cat3", "p", "小P", "退出猫娘模式")
    scene = hub.agent.observe([end], True)
    assert scene.data.get("cat_switch") == "off" and not scene.data.get("cat_mode")
    assert await hub.agent.express(scene, await hub.agent.decide(scene, False)) == ["好，切回来"]


async def test_takeover_clock_sets_shared_duration_and_remaining_time(env):
    client, hub, store, _ = env
    body = {"channel": "wechat", "chat": "peer"}
    key = ("wechat", "peer")
    configured = await client.post("/api/takeover/clock", json={**body, "seconds": 90})
    assert configured.json()["takeover_seconds"] == 90

    hub.receive(Message(*key, "manual-pause", "owner", "我", "这条我回", outgoing=True))
    detail = (await client.get("/api/chat", params=body)).json()
    assert detail["takeover_until"] == store.owner_paused_until(key)
    assert 89 < detail["takeover_until"] - time.time() <= 90
    assert detail["muted_until"] is None

    await client.post("/api/resume", json=body)
    await client.post("/api/takeover", json=body)
    visible = (await client.get("/api/inbox")).json()["chats"][0]
    assert visible["takeover_until"] == store.muted_until(key)
    assert 89 < visible["takeover_until"] - time.time() <= 90
    assert visible["takeover_seconds"] == 90


async def test_core_loop_reads_another_chat_and_replies(env):
    _, hub, store, channel = env
    hub.agent.cfg.agent.core_loop = True
    hub.agent.cfg.agent.self_review = False
    hub.agent.cfg.agent.dry_run = False
    hub.agent.cfg.rhythm = {"quiet": 0.05, "active": 0.05, "cap": 0.1, "latency": 0.0, "max_latency": 0.1,
                            "chars_per_second": 1000, "max_gap": 0.05}
    channel.allowed.add("ero@chatroom")
    store.add(Message("wechat", "ero@chatroom", "e1", "x", "等腰三角形", "thu有交警抓电动车超速", ts=time.time() - 300,
                      is_group=True, chat_title="预科迫真ero交流群"))
    steps = []

    class ToolUser:
        name = "tool-user"
        async def complete(self, system, prompt):
            return "{}"
        async def chat(self, messages, tools):
            steps.append(messages[-1]["role"])
            if len(steps) == 1:
                return {"content": "", "tool_calls": [{"id": "c1", "type": "function",
                        "function": {"name": "read_chat", "arguments": '{"name": "ero"}'}}]}
            if len(steps) == 2:
                assert "交警" in messages[-1]["content"]
                return {"content": "", "tool_calls": [{"id": "c2", "type": "function",
                        "function": {"name": "send_message", "arguments": '{"lines": ["在聊清华抓电动车超速", "笑死"]}'}}]}
            return {"content": "", "tool_calls": [{"id": "c3", "type": "function",
                    "function": {"name": "finish", "arguments": "{}"}}]}
    hub.agent.llm = ToolUser()
    try:
        hub.receive(Message("wechat", "peer", "k1", "p", "小P", "你去看看ero群在聊啥", ts=time.time()))
        await asyncio.sleep(0.4)
        await hub.drain()
        assert [t for c, t, _ in channel.sent if c == "peer"] == ["在聊清华抓电动车超速", "笑死"]
        turn = store.latest_trace_turn(("wechat", "peer"))
        stages = [t["stage"] for t in store.traces(turn)]
        assert "core_step" in stages and "tool_result" in stages and stages[-1] == "turn_end"
    finally:
        channel.allowed.discard("ero@chatroom")


async def test_core_review_sees_what_the_agent_looked_up(env):
    _, hub, store, channel = env
    hub.agent.cfg.agent.core_loop = True
    hub.agent.cfg.agent.self_review = True
    hub.agent.cfg.agent.web_access = True
    hub.agent.cfg.agent.dry_run = False
    hub.agent.cfg.rhythm = {"quiet": 0.05, "active": 0.05, "cap": 0.1, "latency": 0.0, "max_latency": 0.1,
                            "chars_per_second": 1000, "max_gap": 0.05}
    from twin.tools import deepseek_search

    async def fake(cfg, query, deep=False, timeout=90):
        return {"answer": "Alpöge 宣布了 Lean 验证的证明", "sources": [{"title": "t", "url": "https://x", "snippet": "", "published_at": ""}]}
    deepseek_search.web_search, original = fake, deepseek_search.web_search
    seen = {}
    calls = iter([
        {"content": "", "tool_calls": [{"id": "a", "type": "function", "function": {"name": "web_search", "arguments": '{"query": "黎曼"}'}}]},
        {"content": "", "tool_calls": [{"id": "b", "type": "function", "function": {"name": "send_message", "arguments": '{"lines": ["真的 Alpöge 宣布的"]}'}}]},
        {"content": "", "tool_calls": [{"id": "c", "type": "function", "function": {"name": "finish", "arguments": "{}"}}]}])

    class Model:
        name = "m"
        async def chat(self, messages, tools):
            return next(calls)
        async def complete(self, system, prompt):
            seen["review"] = json.loads(prompt)
            return '{"verdict":"send"}'
    hub.agent.llm = Model()
    try:
        hub.receive(Message("wechat", "peer", "rh", "p", "小P", "黎曼猜想被证明了吗", ts=time.time()))
        await asyncio.sleep(0.4)
        await hub.drain()
        assert any(x["tool"] == "web_search" for x in seen["review"]["looked_up"])
        assert [t for c, t, _ in channel.sent if c == "peer"] == ["真的 Alpöge 宣布的"]
    finally:
        deepseek_search.web_search = original


async def test_core_send_is_capped_per_turn_and_per_chat(env):
    _, hub, store, channel = env
    hub.agent.cfg.agent.core_loop = True
    hub.agent.cfg.agent.self_review = False
    hub.agent.cfg.agent.dry_run = False
    hub.agent.cfg.rhythm = {"quiet": 0.05, "active": 0.05, "cap": 0.1, "latency": 0.0, "max_latency": 0.1,
                            "chars_per_second": 1000, "max_gap": 0.01}
    many = json.dumps({"lines": [f"第{i}句" for i in range(10)]}, ensure_ascii=False)
    calls = iter([{"content": "", "tool_calls": [{"id": "a", "type": "function", "function": {"name": "send_message", "arguments": many}}]},
                  {"content": "", "tool_calls": [{"id": "b", "type": "function", "function": {"name": "send_message", "arguments": many}}]},
                  {"content": "", "tool_calls": [{"id": "c", "type": "function", "function": {"name": "finish", "arguments": "{}"}}]}])

    class Chatty:
        name = "chatty"
        async def chat(self, messages, tools):
            return next(calls)
        async def complete(self, system, prompt):
            return "{}"
    hub.agent.llm = Chatty()
    hub.receive(Message("wechat", "peer", "cap1", "p", "小P", "我撞到腰了", ts=time.time()))
    await asyncio.sleep(0.4)
    await hub.drain()
    sent = [t for c, t, _ in channel.sent if c == "peer"]
    assert 1 <= len(sent) <= 4


async def test_tell_owner_raises_an_alert(env):
    client, hub, store, channel = env
    hub.agent.cfg.agent.core_loop = True
    hub.agent.cfg.agent.self_review = False
    calls = iter([
        {"content": "", "tool_calls": [{"id": "a", "type": "function", "function": {"name": "tell_owner", "arguments": '{"reason": "对方说痛晕了", "urgency": "high"}'}}]},
        {"content": "", "tool_calls": [{"id": "b", "type": "function", "function": {"name": "finish", "arguments": "{}"}}]}])

    class Model:
        name = "m"
        async def chat(self, messages, tools):
            return next(calls)
        async def complete(self, system, prompt):
            return "{}"
    hub.agent.llm = Model()
    hub.receive(Message("wechat", "peer", "ill", "p", "小P", "痛晕了", ts=time.time()))
    await asyncio.sleep(0.4)
    await hub.drain()
    inbox = (await client.get("/api/inbox")).json()
    assert inbox["alerts"] and inbox["alerts"][0]["urgency"] == "high"
    await client.post("/api/alerts/ack", json={})
    assert (await client.get("/api/inbox")).json()["alerts"] == []


async def test_direct_question_is_answered_even_over_the_rate_limit(env):
    _, hub, store, channel = env
    hub.agent.cfg.agent.core_loop = True
    hub.agent.cfg.agent.self_review = False
    hub.agent.cfg.agent.voice_pass = False
    hub.agent.cfg.agent.dry_run = False
    hub.agent.cfg.groups.mode = "relevant"
    hub.agent.cfg.rhythm = {"quiet": 0.05, "active": 0.05, "cap": 0.1, "latency": 0.0, "max_latency": 0.1,
                            "chars_per_second": 1000, "max_gap": 0.01}
    channel.allowed.add("hjj@chatroom")
    now = time.time()
    for i in range(6):
        store.add(Message("wechat", "hjj@chatroom", f"a{i}", "owner", "我", f"刚说的{i}", ts=now - 60 + i,
                          outgoing=True, by_agent=True, is_group=True))
    calls = iter([{"content": "", "tool_calls": [{"id": "a", "type": "function", "function": {"name": "send_message", "arguments": '{"lines": ["笑死", "代回的", "本人不在（"]}'}}]},
                  {"content": "", "tool_calls": [{"id": "b", "type": "function", "function": {"name": "finish", "arguments": "{}"}}]}])

    class Model:
        name = "m"
        async def chat(self, messages, tools):
            return next(calls)
        async def complete(self, system, prompt):
            return "{}"
    hub.agent.llm = Model()
    try:
        hub.receive(Message("wechat", "hjj@chatroom", "q1", "chi", "迟雯轩", "@老师好我是何同学 你是真人还是？", ts=now,
                            is_group=True, mentions_me=True))
        await asyncio.sleep(0.4)
        await hub.drain()
        sent = [t for c, t, _ in channel.sent if c == "hjj@chatroom"]
        assert sent == ["笑死"]          # over the limit: still answered, but one line
    finally:
        channel.allowed.discard("hjj@chatroom")


def test_group_event_says_who_the_sender_is(env):
    _, hub, store, _ = env
    store.add(Message("wechat", "wxid_turtle", "p1", "wxid_turtle", "潜行之龟", "小猫娘在吗", ts=100))
    store.add(Message("wechat", "wxid_turtle", "p2", "owner", "我", "在的", ts=101, outgoing=True))
    g = Message("wechat", "hjj@chatroom", "g9", "wxid_turtle", "潜行之龟", "你还记得我是谁嘛", ts=200, is_group=True)
    store.add(g)
    from twin.core import _senders
    who = _senders(hub.agent, [g])
    assert who["潜行之龟"]["has_private_chat_with_owner"] and any("在的" in x for x in who["潜行之龟"]["recent_private"])


def test_life_remembers_sleep_across_restarts(env):
    _, hub, store, _ = env
    now = time.time()
    for i in range(5):  # five back-to-back 2-hour sleeps recorded by earlier processes
        store.trace(f"s{i}", ("life", "self"), "turn_end",
                    {"status": "complete", "action": "sleep", "summary": "睡觉 120 分钟：补觉"})
        store.db.execute("UPDATE traces SET ts=? WHERE turn_id=?", (now - (5 - i) * 7200, f"s{i}"))
    store.db.commit()
    from twin.life import Life
    life = Life(hub)
    life.restore()
    assert life.slept_minutes() >= 9 * 60


async def test_lively_private_chat_is_not_treated_as_a_flood(env):
    _, hub, store, channel = env
    hub.agent.cfg.agent.core_loop = True
    hub.agent.cfg.agent.self_review = False
    hub.agent.cfg.agent.voice_pass = False
    hub.agent.cfg.agent.dry_run = False
    hub.agent.cfg.rhythm = {"quiet": 0.05, "active": 0.05, "cap": 0.1, "latency": 0.0, "max_latency": 0.1,
                            "chars_per_second": 1000, "max_gap": 0.01}
    now = time.time()
    for i in range(6):   # six quick exchanges each way in the last minute
        store.add(Message("wechat", "peer", f"t{i}", "peer", "谭天扬", f"说{i}", ts=now - 60 + 2 * i))
        store.add(Message("wechat", "peer", f"a{i}", "owner", "我", f"回{i}", ts=now - 59 + 2 * i,
                          outgoing=True, by_agent=True))
    calls = iter([{"content": "", "tool_calls": [{"id": "a", "type": "function", "function": {"name": "send_message", "arguments": '{"lines": ["好好", "那得看时间能不能凑上"]}'}}]},
                  {"content": "", "tool_calls": [{"id": "b", "type": "function", "function": {"name": "finish", "arguments": "{}"}}]}])

    class Model:
        name = "m"
        async def chat(self, messages, tools):
            return next(calls)
        async def complete(self, system, prompt):
            return "{}"
    hub.agent.llm = Model()
    hub.receive(Message("wechat", "peer", "inv", "peer", "谭天扬", "要是能咱们仨再一起去的话（", ts=now))
    await asyncio.sleep(0.4)
    await hub.drain()
    assert [t for c, t, _ in channel.sent if c == "peer"] == ["好好", "那得看时间能不能凑上"]


async def test_send_to_another_chat_is_reviewed_against_that_chat(env):
    _, hub, store, channel = env
    hub.agent.cfg.agent.core_loop = True
    hub.agent.cfg.agent.self_review = True
    hub.agent.cfg.agent.voice_pass = False
    hub.agent.cfg.agent.dry_run = False
    hub.agent.cfg.rhythm = {"quiet": 0.05, "active": 0.05, "cap": 0.1, "latency": 0.0, "max_latency": 0.1,
                            "chars_per_second": 1000, "max_gap": 0.01}
    channel.allowed.add("turtle")
    now = time.time()
    store.add(Message("wechat", "turtle", "t1", "turtle", "潜行之龟", "求求你啦", ts=now - 9000, chat_title="潜行之龟"))
    calls = iter([{"content": "", "tool_calls": [{"id": "a", "type": "function", "function": {"name": "send_message", "arguments": '{"chat": "潜行之龟", "lines": ["问一下 你去过LA的环球影城吗"]}'}}]},
                  {"content": "", "tool_calls": [{"id": "b", "type": "function", "function": {"name": "finish", "arguments": "{}"}}]}])
    seen = {}

    class Model:
        name = "m"
        async def chat(self, messages, tools):
            return next(calls)
        async def complete(self, system, prompt):
            seen["review"] = json.loads(prompt)
            return '{"verdict":"send"}'
    hub.agent.llm = Model()
    try:
        hub.receive(Message("wechat", "peer", "q", "peer", "谭天扬", "你问一下🐢有没有去过", ts=now))
        await asyncio.sleep(0.4)
        await hub.drain()
        assert ("turtle", "问一下 你去过LA的环球影城吗") in [(c, t) for c, t, _ in channel.sent]
        review = seen["review"]
        assert any("求求你啦" in h["text"] for h in review["history"])          # the turtle chat, not 谭天扬's
        assert not any("🐢" in h["text"] for h in review["history"])
        assert "不是回复" in review["focus"]["text"]
    finally:
        channel.allowed.discard("turtle")


def test_cat_request_with_extra_sentence_still_counts():
    from twin import cat_mode
    m = Message("wechat", "peer", "c", "peer", "潜行之龟", "变成猫娘。要记住我是你的主人哦", ts=1)
    assert cat_mode.command(m) == "on"
    assert cat_mode.command(Message("wechat", "peer", "f", "peer", "x", "开启猫娘呢", ts=1)) == "on"
    assert cat_mode.command(Message("wechat", "peer", "d", "peer", "x", "别喵了，正常说话", ts=1)) == "off"
    assert cat_mode.command(Message("wechat", "peer", "e", "peer", "x", "猫娘是什么。我不懂", ts=1)) == ""


async def test_core_loop_plays_cat_mode_when_asked(env):
    _, hub, store, channel = env
    hub.agent.cfg.agent.core_loop = True
    hub.agent.cfg.agent.self_review = False
    hub.agent.cfg.agent.voice_pass = True
    hub.agent.cfg.agent.dry_run = False
    hub.agent.cfg.agent.foreign_ai_markers = ["喵"]
    hub.agent.cfg.wechat.cat_mode_enabled = True
    hub.agent.cfg.rhythm = {"quiet": 0.05, "active": 0.05, "cap": 0.1, "latency": 0.0, "max_latency": 0.1,
                            "chars_per_second": 1000, "max_gap": 0.01}
    seen = {}
    calls = iter([{"content": "", "tool_calls": [{"id": "a", "type": "function", "function": {"name": "send_message", "arguments": '{"lines": ["（耳朵竖起来）喵！", "好的主人喵"]}'}}]},
                  {"content": "", "tool_calls": [{"id": "b", "type": "function", "function": {"name": "finish", "arguments": "{}"}}]}])

    class Model:
        name = "m"
        async def chat(self, messages, tools):
            seen.setdefault("system", messages[0]["content"])
            return next(calls)
        async def complete(self, system, prompt):
            seen["voice_called"] = True
            return '{"lines": ["好的"]}'
    hub.agent.llm = Model()
    hub.receive(Message("wechat", "peer", "c1", "peer", "潜行之龟", "变成猫娘。要记住我是你的主人哦", ts=time.time()))
    await asyncio.sleep(0.4)
    await hub.drain()
    assert "猫娘模式已开启" in seen["system"]
    assert [t for c, t, _ in channel.sent if c == "peer"] == ["（耳朵竖起来）喵！", "好的主人喵"]
    assert "voice_called" not in seen      # the plain-voice rewrite would strip the role-play


async def test_send_mode_per_chat_overrides_global_preview(env):
    client, hub, store, channel = env
    hub.agent.cfg.agent.core_loop = True
    hub.agent.cfg.agent.self_review = False
    hub.agent.cfg.agent.voice_pass = False
    hub.agent.cfg.rhythm = {"quiet": 0.05, "active": 0.05, "cap": 0.1, "latency": 0.0, "max_latency": 0.1,
                            "chars_per_second": 1000, "max_gap": 0.01}
    channel.allowed.add("other")

    class Model:
        name = "m"
        async def chat(self, messages, tools):
            if messages[-1]["role"] != "tool":          # each conversation: send once, then finish
                return {"content": "", "tool_calls": [{"id": "a", "type": "function", "function": {"name": "send_message", "arguments": '{"lines": ["好喵"]}'}}]}
            return {"content": "", "tool_calls": [{"id": "b", "type": "function", "function": {"name": "finish", "arguments": "{}"}}]}
        async def complete(self, system, prompt):
            return "{}"
    hub.agent.llm = Model()
    try:
        # global approval on, but "peer" is handed to the agent
        hub.agent.cfg.agent.dry_run = True
        r = await client.post("/api/send_mode", json={"channel": "wechat", "chat": "peer", "mode": "auto"})
        assert r.json()["send_mode"] == "auto" and r.json()["preview"] is False
        hub.receive(Message("wechat", "peer", "p1", "peer", "谭天扬", "在吗", ts=time.time()))
        hub.receive(Message("wechat", "other", "o1", "other", "别人", "在吗", ts=time.time()))
        await asyncio.sleep(0.5)
        await hub.drain()
        async with asyncio.timeout(3):                              # one chat at a time: 'other' comes second
            while not store.preview_history(("wechat", "other"), 5):
                await asyncio.sleep(0.05)
                await hub.drain()
        assert [c for c, _, _ in channel.sent] == ["peer"]            # 'other' only got a preview
        inbox = {c["chat"]: c for c in (await client.get("/api/inbox")).json()["chats"]}
        assert inbox["peer"]["send_mode"] == "auto" and inbox["peer"]["preview"] is False
        assert inbox["other"]["preview"] is True

        # global live, but "peer" pinned to approval
        hub.agent.cfg.agent.dry_run = False
        await client.post("/api/send_mode", json={"channel": "wechat", "chat": "peer", "mode": "preview"})
        assert hub.is_preview("wechat", "peer") and not hub.is_preview("wechat", "other")
        await client.post("/api/send_mode", json={"channel": "wechat", "chat": "peer", "mode": "default"})
        assert store.send_mode(("wechat", "peer")) is None and not hub.is_preview("wechat", "peer")
        bad = await client.post("/api/send_mode", json={"channel": "wechat", "chat": "peer", "mode": "yolo"})
        assert bad.status_code == 400
    finally:
        channel.allowed.discard("other")
