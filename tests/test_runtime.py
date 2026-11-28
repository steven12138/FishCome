import asyncio
import json
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from telethon import events, types

from twin.agent import Agent, bubbles
from twin.channels.console import Console
from twin.channels.telegram import Telegram
from twin.config import Config
from twin.events import Message
from twin.hub import Hub
from twin.memory.store import Store
from twin.memory.style import Style


def msg(i, text="嗨", **kwargs):
    return Message("console", "a", str(i), "peer", "对方", text, **kwargs)


def choice(scene, action, strength=4):
    return {"action": action, "focus": scene["incoming"][-1]["id"], "strength": strength,
            "cue": "问一句"}


class Model:
    name = "fixture"

    def __init__(self):
        self.plans, self.drafts = [], []
        self.action = "answer"
        self.text = "第一句\n第二句"
        self.planning = asyncio.Event()
        self.paused = False

    async def complete(self, system, prompt):
        scene = json.loads(prompt)
        if "followup" in scene:
            self.plans.append(scene)
            self.planning.set()
            if self.paused:
                self.paused = False
                await asyncio.Future()
            return json.dumps({"options": [choice(scene, self.action)]})
        self.drafts.append(scene)
        return self.text


@pytest.fixture
def setup(tmp_path):
    config = Config(tmp_path, {})
    config.rhythm = dict(quiet=0, active=0, cap=0, mentioned=0, max_latency=0, max_gap=0, followup=0)
    store, model = Store(tmp_path / "test.sqlite"), Model()
    previews = []
    hub = Hub(Agent(config, store, model), [Console()], previews.append)
    yield hub, model, previews
    store.db.close()


async def test_burst_dedup_and_preview(setup):
    hub, model, previews = setup
    hub.receive(msg(1, "周六？"))
    hub.receive(msg(2, "刚说错了，周日"))
    hub.receive(msg(2, "刚说错了，周日"))
    await hub.drain()
    assert [m["text"] for m in model.plans[0]["incoming"]] == ["周六？", "刚说错了，周日"]
    assert len(model.plans) == 1 and len(previews) == 2
    assert len(hub.agent.store.recent(("console", "a"), 10)) == 2


async def test_private_interrupt_in_generation(setup):
    hub, model, previews = setup
    model.paused = True
    hub.receive(msg(1))
    await asyncio.wait_for(model.planning.wait(), 1)
    hub.receive(msg(2))
    await hub.drain()
    assert [m["id"] for m in model.plans[1]["incoming"]] == ["1", "2"]
    assert len(previews) == 2 and len(model.drafts) == 1


async def test_inflight_receipt_before_replan(setup):
    hub, model, _ = setup
    hub.agent.cfg.agent.dry_run = False
    entered, release = asyncio.Event(), asyncio.Event()
    sent = []

    async def send(target, text):
        sent.append((target.msg_id, text))
        if len(sent) == 1:
            entered.set()
            await release.wait()
        return replace(target, msg_id=f"out{len(sent)}", outgoing=True, by_agent=True, text=text)

    hub.channels["console"].send = send
    hub.receive(msg(1))
    await asyncio.wait_for(entered.wait(), 1)
    hub.receive(msg(2))
    release.set()
    await hub.drain()
    assert sent == [("1", "第一句"), ("2", "第一句"), ("2", "第二句")]
    assert [m["id"] for m in model.plans[1]["history"]] == ["out1"]


async def test_one_mind_handles_one_conversation_at_a_time(setup):
    hub, model, previews = setup
    entered, release = asyncio.Event(), asyncio.Event()
    original = model.complete

    async def block_first(system, prompt):
        if json.loads(prompt)["incoming"][0]["id"] == "1" and not release.is_set():
            entered.set()
            await release.wait()
        return await original(system, prompt)
    model.complete = block_first
    hub.receive(msg(0, is_group=True))
    hub.receive(msg(1, is_group=True, mentions_me=True))
    await asyncio.wait_for(entered.wait(), 1)
    hub.receive(msg(2, is_group=True, reply_to_me=True))
    hub.receive(replace(msg(3), chat_id="b"))
    await asyncio.sleep(0.3)
    # The other chat waits while the agent is busy thinking about the group.
    assert not any(p["incoming"][0]["id"] == "3" for p in model.plans)
    release.set()
    await hub.drain()
    ids = [[m["id"] for m in p["incoming"]] for p in model.plans]
    assert ids[0] == ["1"] and ["3"] in ids and ["2"] in ids


async def test_takeover_is_persistent_and_chat_scoped(setup):
    hub, model, previews = setup
    model.paused = True
    hub.receive(msg(1))
    await asyncio.wait_for(model.planning.wait(), 1)
    hub.receive(msg(2, outgoing=True))
    hub.receive(msg(3))
    hub.receive(replace(msg(4), chat_id="b"))
    await hub.drain()
    assert len(previews) == 2
    assert hub.agent.store.muted(("console", "a"))
    assert not hub.agent.store.muted(("console", "b"))


@pytest.mark.parametrize("action,plans", [("listen", 1), ("wait", 2)])
async def test_silence_and_bounded_wait(setup, action, plans):
    hub, model, previews = setup
    model.action = action
    hub.receive(msg(1))
    await hub.drain()
    assert len(model.plans) == plans and not previews and not model.drafts
    assert model.plans[-1]["followup"] == (plans == 2)


async def test_competing_options_and_invalid_focus(setup):
    hub, model, _ = setup
    scene = hub.agent.observe([msg(1)], True)
    for options, expected in [
        ([dict(action="answer", strength=5, focus="invented")], "listen"),
        ([dict(action="answer", strength=2, focus="1")], "listen"),
        ([dict(action="answer", strength=4, focus="1"), dict(action="listen", strength=4, focus="1")], "listen"),
        ([dict(action="clarify", strength=4, focus="1"), dict(action="ack", strength=3, focus="1")], "clarify"),
    ]:
        model.complete = AsyncMock(return_value=json.dumps({"options": options}))
        assert (await hub.agent.decide(scene, False)).action == expected


async def test_group_relevance_wakes_on_name_and_logs(setup):
    hub, model, previews = setup
    hub.agent.cfg.groups.mode = "relevant"
    hub.agent.cfg.agent.owner_name = "subit"
    hub.agent.cfg.contacts["console:a"] = {"aliases": ["subit"]}
    hub.receive(msg(0, "今晚吃什么", is_group=True))
    assert ("console", "a") not in hub.sessions
    hub.receive(msg(1, "subit 你觉得呢", is_group=True))
    assert ("console", "a") in hub.sessions
    await hub.drain()
    assert previews
    rows = hub.agent.store.relevance(("console", "a"))
    assert rows and rows[-1]["wake"] is True and rows[-1]["reasons"]


async def test_group_mentions_mode_ignores_name_without_at(setup):
    hub, model, _ = setup
    hub.agent.cfg.groups.mode = "mentions"
    hub.agent.cfg.agent.owner_name = "subit"
    hub.agent.cfg.contacts["console:a"] = {"aliases": ["subit"]}
    hub.receive(msg(0, "subit 在吗", is_group=True))
    assert ("console", "a") not in hub.sessions
    hub.receive(msg(1, "大家晚上好", is_group=True, mentions_me=True))
    assert ("console", "a") in hub.sessions
    await hub.drain()


def test_owner_style_excludes_agent_and_incoming():
    style = Style.learn([msg(1, "电影几号", ts=100), msg(2, "周五", outgoing=True, ts=105),
                         msg(3, "希望对你有帮助", outgoing=True, by_agent=True, ts=110)])
    assert style.own == ["周五"] and style.latencies == [5]
    assert style.examples("电影", 1)[0]["owner"] == ["周五"]
    assert bubbles("</thinking_mode>\n周日\n希望对你有帮助", style, 3) == ["周日"]
    assert bubbles("<think>draft</think>\n周日", style, 3) == []
    assert bubbles("希望对你有帮助", Style(own=["希望对你有帮助呀"]), 1)


def tg_event(i, chat, text, *, out=False, group=False, mentioned=False):
    native = types.Message(id=i, peer_id=types.PeerChat(chat) if group else types.PeerUser(chat),
                           from_id=types.PeerUser(7 if out else 42), date=datetime.now(timezone.utc),
                           message=text, out=out, mentioned=mentioned)
    return events.NewMessage.build(types.UpdateNewMessage(native, 1, 1), self_id=7)


async def test_telegram_sdk_adaptation_and_send_echo(setup):
    hub, model, previews = setup
    client = AsyncMock()
    tg = Telegram(client, ["42"])
    tg.allowed = {"42", "-20"}
    tg.owner_id = 7
    hub.channels = {"telegram": tg}
    await tg.on_message(tg_event(1, 41, "outside"), hub)
    await tg.on_message(tg_event(2, 20, "group chatter", group=True), hub)
    assert not hub.sessions
    await tg.on_message(tg_event(3, 20, "@owner 周几", group=True, mentioned=True), hub)
    await hub.drain()
    assert len(previews) == 2 and not model.plans[-1]["local_tools"]
    client.send_message.assert_not_called()
    model.text = "周三"
    hub.agent.cfg.agent.dry_run = False
    echoes = []
    async def send(peer, text, **kwargs):
        echo = tg_event(5, peer, text, out=True)
        echoes.append(asyncio.create_task(tg.on_message(echo, hub)))
        await asyncio.sleep(0)
        return echo.message
    client.send_message.side_effect = send
    await tg.on_message(tg_event(4, 42, "周几？"), hub)
    await hub.drain()
    await asyncio.gather(*echoes)
    recent = hub.agent.store.recent(("telegram", "42"), 10)
    assert recent[-1].by_agent and len(recent) == 2
    assert not hub.agent.store.muted(("telegram", "42"))
    await tg.on_message(tg_event(6, 42, "我自己回", out=True), hub)
    assert hub.agent.store.muted(("telegram", "42"))
    tg.on_typing(types.UpdateChatUserTyping(20, types.PeerUser(7), types.SendMessageTypingAction()), hub)
    assert hub.agent.store.muted(("telegram", "-20"))


async def test_telegram_cannot_request_local_tools(setup):
    hub, model, _ = setup
    scene = hub.agent.observe([replace(msg(1, "用 Python 算一下"), channel="telegram")], True)
    model.complete = AsyncMock(return_value=json.dumps({"options": [choice(scene.data, "research", 5)]}))
    assert (await hub.agent.decide(scene, False)).action == "listen"


async def test_new_input_wakes_semantic_wait(setup):
    hub, model, preview = setup
    hub.agent.cfg.rhythm["followup"] = 120
    model.action = "wait"
    hub.receive(msg(1))
    await asyncio.wait_for(model.planning.wait(), 1)
    await asyncio.sleep(0)
    model.action = "ack"
    hub.receive(msg(2, "场次出来了"))
    await asyncio.wait_for(hub.drain(), 1)
    assert len(preview) == 1
    assert [m["id"] for m in model.plans[-1]["incoming"]] == ["1", "2"]


async def test_debounce_cap_overrides_long_quiet_window(setup):
    hub, model, _ = setup
    hub.agent.cfg.rhythm.update(cap=.03, quiet=60, active=60)
    hub.receive(msg(1))
    await asyncio.sleep(.01)
    assert not model.plans
    hub.receive(msg(2))
    await asyncio.wait_for(hub.drain(), 1)
    assert len(model.plans) == 1 and len(model.plans[0]["incoming"]) == 2


def test_wechat_history_idempotent_and_cross_chat_style(setup, tmp_path):
    from twin.memory.imports import import_wechat
    hub, _, _ = setup
    path = tmp_path / "history.jsonl"
    shared = {"chat_id": "contact", "msg_id": "1", "sender_id": "p", "text": "私人话题", "ts": 101, "outgoing": False}
    own = dict(shared, msg_id="2", sender_id="owner", text="私人话题的回答", ts=103, outgoing=True)
    path.write_text("\n".join(json.dumps(m) for m in (shared, own)))
    assert import_wechat(path, hub.agent.store) == 2
    assert import_wechat(path, hub.agent.store) == 0
    assert not hub.sessions
    hub.agent.cfg.contacts["console:a"] = {"style_source": "wechat:contact"}
    scene = hub.agent.observe([msg(3, "私人话题")], True)
    assert scene.data["style"]["owner_samples"] == 1
    assert not scene.data["examples"] and not scene.data["history"]


async def test_turn_trace_records_full_decision_chain(setup):
    hub, model, _ = setup
    hub.receive(msg(1, "在吗"))
    await hub.drain()
    turn_id = hub.agent.store.db.execute(
        "SELECT turn_id FROM turns ORDER BY rowid DESC LIMIT 1").fetchone()[0]
    assert turn_id
    trace = hub.agent.store.traces(turn_id)
    stages = {item["stage"] for item in trace}
    assert {"turn_start", "scene", "rhythm", "decide_request", "decide_response",
            "decide_parsed", "express_request", "express_response", "express_bubbles",
            "delivery", "turn_end"} <= stages
    parsed = next(item["payload"] for item in trace if item["stage"] == "decide_parsed")
    assert parsed["chosen"]["action"] == "answer" and parsed["valid"]
    assert len([item for item in trace if item["stage"] == "delivery"]) == 2


def test_persistent_interest_rotation_and_follow_up(setup):
    from twin.interests import Interests
    hub, _, _ = setup
    interests = Interests(hub.agent)
    interests.cfg.interests = ["天文", "历史"]
    store = hub.agent.store
    assert interests.next_topic() == "天文"
    store.begin_visit("天文")
    found = {"source": "https://example.org", "quote": "eclipse", "next_question": "何时可见？"}
    store.save_finding("天文", found)
    assert interests.next_topic() == "历史"
    assert hub.agent.observe([msg(1, "说说天文")], True).data["reading"] == [found]
    assert hub.agent.observe([msg(2, "电影几点")], True).data["reading"] == []
