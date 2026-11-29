import asyncio
import json
import time
from dataclasses import replace

import pytest

from twin.agent import Agent
from twin.channels.wechat_notifications import WeChatNotifications
from twin.config import Config
from twin.events import Message
from twin.hub import Hub
from twin.llm import EchoLLM
from twin.memory.store import Store
from twin.takeover import TakeoverGate


@pytest.fixture
async def setup(tmp_path, monkeypatch):
    cfg = Config(tmp_path, {})
    cfg.mind.presence = False
    cfg.mind.glance_seconds = 0
    cfg.rhythm = dict(quiet=0, active=0, cap=0, mentioned=0, max_gap=0, max_latency=0)
    store = Store(tmp_path / "test.db")
    for key, title in (("p", "小P"), ("q", "小Q"), ("a", "同名"), ("b", "同名"), ("g@chatroom", "群")):
        store.add(Message("wechat", key, "0", key, title, "先前说的事", chat_title=title))
    path = tmp_path / "notifications.json"
    channel = WeChatNotifications(cfg, store, path)
    monkeypatch.setattr("twin.channels.wechat_notifications.wechat_focused", lambda: False)
    hub = Hub(Agent(cfg, store, EchoLLM()), [channel], lambda _: None, TakeoverGate(.2))
    yield hub, channel, store
    await hub.close()
    store.db.close()


def banner(title, body, ident, at=None, app="wechat"):
    return dict(summary=title, body=body, id=ident, desktopEntry=app,
                timestamp=(time.time() if at is None else at) * 1000)


def write(ch, *rows):
    ch.path.write_text(json.dumps({"notifications": rows}))


async def test_notification_gate_scope_and_delivery_boundary(setup):
    hub, ch, store = setup
    hub.agent.cfg.agent.dry_run = False
    hub.gate.watch()
    write(ch, banner("小P", "人呢", "one"), banner("同名", "哪一个", "amb"),
          banner("群", "甲: 收到", "grp"), banner("小P", "not WeChat", "bad", app="other"),
          banner("小P", "stale", "old", ch.started - 100))
    await ch.poll(hub)
    await asyncio.sleep(0)
    pending = hub.gate.snapshot()["pending"]
    assert len(pending) == 2 and len(ch.unresolved) == 1
    unmatched = next(p for p in pending if p["chat"].startswith("unmatched:"))
    assert hub.gate.decide(unmatched["id"], "ignore")
    p = next(p for p in pending if p["chat"] == "p")
    assert p["text"] == "人呢" and p["chat"] == "p"
    hub.gate.decide(p["id"], "agent")
    await asyncio.gather(*hub._tasks)
    await hub.drain()
    assert store.last_turn(("wechat", "p"), True)["outcome"] == "preview"
    pv, = store.preview_history(("wechat", "p"), 10)
    with pytest.raises(ValueError, match="只生成预览"):
        await hub.send_preview(("wechat", "p"), pv.msg_id)
    assert len(store.preview_history(("wechat", "p"), 10)) == 1
    assert len(store.recent(("wechat", "p"), 10)) == 2
    await ch.poll(hub)
    assert not hub.gate.pending


async def test_model_selects_ready_chats_and_batches_bubbles(setup):
    hub, ch, store = setup
    class Picker(EchoLLM):
        async def complete(self, system, prompt):
            data = json.loads(prompt)
            if "chats" in data:
                return json.dumps({"index": next(c["index"] for c in data["chats"] if c["preview"] == "稍等")})
            return await super().complete(system, prompt)
    hub.agent.llm = Picker()
    write(ch, banner("小P", "在吗", "1"), banner("小P", "今天几点", "2"), banner("小Q", "稍等", "3"))
    await ch.poll(hub)
    for _ in range(100):
        if not hub.mind.queue:
            break
        await asyncio.sleep(.01)
    await hub.drain()
    assert [entry["chat"] for entry in hub.mind.recent] == ["q", "p"]
    assert hub.mind.recent[0]["detail"] == "model"
    turn = store.traces(store.latest_turn_id(("wechat", "p")))
    assert [m["text"] for m in turn[0]["payload"]["batch"]] == ["在吗", "今天几点"]


async def test_scope_changes_and_owner_cancels_queued_turn(setup):
    hub, ch, store = setup
    hub.agent.cfg.mind.glance_seconds = 100
    ch.cfg.scope = "all"
    ch.cfg.blocklist = ["小Q"]
    write(ch, banner("小P", "排队", "1"), banner("小Q", "忽略", "2"), banner("群", "甲: 早", "3"))
    await ch.poll(hub)
    key = ("wechat", "p")
    assert key in hub.mind.queue and store.attention_messages(key)
    assert store.recent(("wechat", "g@chatroom"), 1)[0].sender_name == "甲"
    hub.owner_typing(key)
    assert not hub.mind.queue and not store.attention_messages(key)
    assert store.recent(("wechat", "q"), 1)[0].msg_id == "0"


async def test_due_survives_restart_and_duplicate_banner(setup):
    hub, ch, store = setup
    hub.agent.cfg.mind.glance_seconds = 100
    write(ch, banner("小P", "下次看", "1"))
    await ch.poll(hub)
    saved = store.attention_messages()
    await hub.close()
    channel2 = WeChatNotifications(hub.agent.cfg, store, ch.path)
    hub2 = Hub(hub.agent, [channel2], lambda _: None)
    task = asyncio.create_task(channel2.run(hub2))
    try:
        for _ in range(100):
            if channel2.last_poll:
                break
            await asyncio.sleep(.01)
        assert channel2.started == ch.started
        assert saved == store.attention_messages()
        assert hub2.mind.queue[("wechat", "p")].unread == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await hub2.close()


async def test_recall_old_evidence_and_human_interest_only(setup):
    hub, _, store = setup
    cfg, agent = hub.agent.cfg, hub.agent
    cfg.agent.context_messages = 2
    owner = Message("wechat", "p", "old", "owner", "我", "观测台周五开放", ts=1, outgoing=True)
    store.add(owner)
    store.add(replace(owner, chat_id="q", text="观测台私密地点"))
    store.add(replace(owner, msg_id="bot", by_agent=True, text="观测台机器人说法", ts=2))
    for i in range(1201):
        store.add(replace(owner, msg_id=f"x{i}", outgoing=False, text="普通消息", ts=i+3))
    for i, chat in enumerate(("p", "q", "p")):
        store.add(replace(owner, chat_id=chat, msg_id=f"topic{i}", text="我在用 Claude", ts=i+1300))
        store.add(replace(owner, chat_id=chat, msg_id=f"bot{i}", text="去拍照", by_agent=True, ts=i+1310))
    incoming = replace(owner, msg_id="new", outgoing=False, text="观测台哪天开", ts=1400)
    scene = agent.observe([incoming], True).data
    assert [m["id"] for m in scene["recalled"]] == ["old"]
    assert len(scene["history"]) == 2
    assert "AI 和语言模型" in scene["interests"] and "摄影" not in scene["interests"]


async def test_reflection_tracks_new_incoming_and_skips_bot(setup):
    hub, _, store = setup
    prompts = []
    class Memory:
        async def complete(self, system, prompt):
            prompts.append(json.loads(prompt))
            return "对方改了时间"
    hub.agent.llm = Memory()
    key = ("wechat", "p")
    await hub.agent.reflect(key, force=True)
    for i in range(26):
        store.add(Message(*key, f"m{i}", "peer", "P", "临时改时间"))
    store.add(Message(*key, "bot", "owner", "我", "旧机器人", by_agent=True, outgoing=True))
    assert hub.agent.needs_reflection(key)
    await hub.agent.reflect(key)
    assert not hub.agent.needs_reflection(key)
    assert all(m["text"] != "旧机器人" for m in prompts[-1]["transcript"])


async def test_unknown_contact_shows_inbox_without_borrowing_identity(setup):
    hub, ch, store = setup
    write(ch, banner("新人", "第一次打招呼", "x"), banner("新人", "另一条", "y"))
    await ch.poll(hub)
    rows = [r for r in hub.inbox() if r["title"] == "新人"]
    assert len(rows) == 2 and rows[0]["chat"] != rows[1]["chat"]
    assert not hub.mind.queue and not hub.sessions
    ch.refresh_contacts()
    assert "新人" not in ch.by_title
    target = hub.wake(("wechat", rows[0]["chat"]))
    await hub.drain()
    assert target.kind == "notification" and store.preview_history(target.key, 1)


async def test_cached_style_report_preserves_agent_provenance(setup):
    from twin.style_report import run_style_report
    hub, _, store = setup
    for i in range(10):
        for kind, text, agent in (("h", "哦这样", False), ("b", "好的主人喵", True)):
            store.add(Message("wechat", "p", f"{kind}{i}", "owner", "我", text,
                              ts=1000+i*20+(5 if agent else 0), outgoing=True, by_agent=agent))
        store.add(Message("wechat", "filehelper", str(i), "owner", "我", "测试喵", outgoing=True))
    # Use the database name opened by the public report entry point.
    import sqlite3
    cfg = hub.agent.cfg
    dest = sqlite3.connect(cfg.data_dir / "messages.sqlite3")
    store.db.backup(dest)
    dest.close()
    profile = run_style_report(cfg, per_chat=100, from_store=True)
    assert profile["owner_messages"] == 10 and "喵" not in profile["persona"]
    assert store.db.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 35


async def test_native_filehelper_owner_input_and_agent_echo(setup):
    hub, _, store = setup
    class Sandbox:
        name = "wechat"
        def allows(self, chat):
            return chat == "filehelper"
    hub.channels["wechat"] = Sandbox()
    m = Message("wechat", "filehelper", "mine", "owner", "我", "在吗", outgoing=True)
    hub.receive(m)
    await hub.drain()
    assert len(store.preview_history(m.key, 10)) == 1
    assert not store.muted(m.key)
    hub.receive(replace(m, msg_id="echo", by_agent=True))
    await hub.drain()
    assert len(store.preview_history(m.key, 10)) == 1


async def test_shutdown_during_ui_hold_recovers_without_dispatch(setup):
    hub, ch, store = setup
    hub.gate.watch()
    write(ch, banner("小P", "回头看看", "new"))
    await ch.poll(hub)
    await asyncio.sleep(0)
    assert not store.attention_messages() and not hub.mind.queue
    await hub.close()
    held, = store.attention_messages(include_holds=True)
    assert held[0].text == "回头看看" and held[1] < 0
    assert not store.preview_history(held[0].key, 5)


async def test_sleep_does_not_delay_wechat_or_serialize_conversations(setup):
    from twin.life import Activity

    hub, ch, store = setup
    now = time.time()
    hub.life.current = Activity("sleep", now, now + 7200)
    started, release = asyncio.Event(), asyncio.Event()

    class SlowFirst(EchoLLM):
        async def complete(self, system, prompt):
            data = json.loads(prompt)
            if "followup" in data and data["incoming"][-1]["text"] == "第一条":
                started.set()
                await release.wait()
            return await super().complete(system, prompt)

    hub.agent.llm = SlowFirst()
    write(ch, banner("小P", "第一条", "slow"))
    await ch.poll(hub)
    await asyncio.wait_for(started.wait(), 1)
    write(ch, banner("小Q", "第二条", "quick"))
    await ch.poll(hub)
    try:
        async with asyncio.timeout(1):
            while not store.preview_history(("wechat", "q"), 1):
                await asyncio.sleep(.01)
        assert hub.life.resting and not store.preview_history(("wechat", "p"), 1)
    finally:
        release.set()
        await hub.drain()


async def test_owner_message_cancels_old_hold_but_new_wechat_message_waits_and_replies(setup):
    hub, ch, store = setup
    cfg = hub.agent.cfg
    cfg.wechat.owner_pause_seconds = .25
    ch.refresh_contacts()
    hub.gate.watch()
    first = Message("wechat", "p", "1", "p", "小P", "第一条")
    hub.receive(first)
    await asyncio.sleep(0)
    assert first.key in hub.gate.pending

    mine = replace(first, msg_id="2", text="我刚回了第一条", outgoing=True)
    hub.receive(mine)
    new = replace(first, msg_id="3", text="后面还有一个问题")
    hub.receive(new)
    await asyncio.sleep(.03)
    assert not hub.gate.snapshot()["pending"]
    assert not store.muted(first.key) and store.owner_paused_until(first.key)
    queued, = store.attention_messages(first.key)
    assert queued[0] == new
    assert not store.preview_history(first.key, 5)
    async with asyncio.timeout(2):
        while not store.preview_history(first.key, 5):
            await asyncio.sleep(.02)
    assert "后面还有一个问题" in store.preview_history(first.key, 1)[0].text
    assert not store.attention_messages(first.key, include_running=True)


async def test_restart_recovers_selected_reply_before_any_send(setup):
    hub, ch, store = setup
    started = asyncio.Event()

    class Slow(EchoLLM):
        async def complete(self, system, prompt):
            started.set()
            await asyncio.Future()

    hub.agent.llm = Slow()
    write(ch, banner("小P", "这一条重启前选中了", "recover"))
    await ch.poll(hub)
    await asyncio.wait_for(started.wait(), 1)
    assert not store.attention_messages()
    assert len(store.attention_messages(include_running=True)) == 1
    await hub.close()

    hub.agent.llm = EchoLLM()
    fresh = Hub(hub.agent, [ch], lambda _: None)
    try:
        assert fresh.restore_attention() == 1
        async with asyncio.timeout(2):
            while not store.preview_history(("wechat", "p"), 1):
                await asyncio.sleep(.02)
        assert len(store.preview_history(("wechat", "p"), 5)) == 1
        assert not store.attention_messages(include_running=True)
    finally:
        await fresh.close()


async def test_cat_mode_is_opt_in_scoped_and_expires(setup):
    hub, ch, store = setup
    ch.refresh_contacts()
    hub.agent.cfg.agent.self_review = False
    hub.agent.cfg.agent.foreign_ai_markers = ["喵"]
    fixed = time.time()
    hub.agent.now = lambda: fixed

    class Chat(EchoLLM):
        async def complete(self, system, prompt):
            data = json.loads(prompt)
            if "followup" not in data:
                return "在呢喵" if "你在当前微信私聊里扮演猫娘" in system else "在呢"
            return await super().complete(system, prompt)

    hub.agent.llm = Chat()
    key = ("wechat", "p")
    opening = Message(*key, "cat1", "p", "小P", "ok？ 那你能陪我扮演小猫娘吗", ts=fixed - 3)
    hub.receive(opening)
    async with asyncio.timeout(2):
        while not store.preview_history(key, 1):
            await asyncio.sleep(.01)
    assert store.preview_history(key, 1)[0].text == "可以啊喵"

    active = replace(opening, msg_id="cat2", text="你在吗", ts=fixed - 2)
    scene = hub.agent.observe([active], True)
    assert scene.data["cat_mode"]
    assert await hub.agent.express(scene, await hub.agent.decide(scene, False)) == ["在呢喵"]
    other = hub.agent.observe([replace(active, chat_id="q")], True)
    assert not other.data.get("cat_mode")

    closing = replace(active, msg_id="cat3", text="恢复正常说话", ts=fixed - 1)
    closed = hub.agent.observe([closing], True)
    assert not closed.data.get("cat_mode")
    assert await hub.agent.express(closed, await hub.agent.decide(closed, False)) == ["好，切回来"]
    hub.agent.now = lambda: fixed + 601
    assert not hub.agent.observe([replace(active, ts=fixed + 601)], True).data.get("cat_mode")


def test_cat_mode_ignores_group_author_quotes_and_negated_text():
    from twin.cat_mode import command

    incoming = Message("wechat", "p", "1", "p", "小P", "开启猫娘模式")
    assert command(incoming) == "on"
    assert command(replace(incoming, is_group=True)) == ""
    assert command(replace(incoming, outgoing=True)) == ""
    assert command(replace(incoming, text="不要开启猫娘模式")) == ""
    assert command(replace(incoming, text="什么叫猫娘模式", quote="小Q：开启猫娘模式")) == ""
    assert command(replace(incoming, text="切回正常模式吧")) == "off"


async def test_cat_persona_handles_invitation_and_filters_meta_dismissal(setup):
    from twin.agent import CAT_VOICE, Decision

    hub, _, store = setup
    agent = hub.agent
    key = ("wechat", "p")
    store.set_cat_mode(key, True)
    incoming = Message(*key, "cat-food", "p", "小P", "来吃猫条")
    scene = agent.observe([incoming], True)

    class Draft:
        async def complete(self, system, prompt):
            assert system.startswith(CAT_VOICE)
            data = json.loads(prompt)
            assert data["roleplay"] and data["bubbles_hint"] == 1
            if data.get("draft"):
                return "（耳朵竖起来）喵，等我蹭一下您的手"
            return "猫条可以有\n这样总行了吧"

    agent.llm = Draft()
    lines = await agent.express(scene, Decision("ack", incoming.msg_id, tone="playful"))
    assert lines == ["（耳朵竖起来）喵，等我蹭一下您的手"]
