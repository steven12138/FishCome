import asyncio
import json
import time

import pytest

from twin.events import Message
from twin.stream import Stream
from test_api_control import env  # noqa: F401  (shared hub fixture)


def _fast(hub):
    cfg = hub.agent.cfg
    cfg.agent.core_loop = True
    cfg.agent.self_review = False
    cfg.agent.voice_pass = False
    cfg.agent.dry_run = False
    cfg.rhythm = {"quiet": 0.05, "active": 0.05, "cap": 0.1, "latency": 0.0, "max_latency": 0.1,
                  "chars_per_second": 1000, "max_gap": 0.01}


def _call(name, args, i="x"):
    return {"content": "", "tool_calls": [{"id": i, "type": "function",
                                           "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}


async def test_a_promise_made_in_one_chat_is_in_mind_in_another(env):
    _, hub, store, channel = env
    _fast(hub)
    channel.allowed.add("turtle")
    store.add(Message("wechat", "turtle", "t0", "turtle", "潜行之龟", "在吗", ts=time.time() - 9000, chat_title="潜行之龟"))
    prompts = []
    script = iter([
        _call("note_todo", {"text": "答应谭天扬去问潜行之龟有没有去过LA环球影城"}, "a"),
        _call("send_message", {"lines": ["好 我问下"]}, "b"),
        _call("finish", {"reason": "答应了去问🐢"}, "c"),
        # next turn, in the turtle chat
        _call("finish", {"reason": "看看"}, "d"),
    ])

    class Model:
        name = "m"
        async def chat(self, messages, tools):
            if len(messages) == 2:
                prompts.append(json.loads(messages[1]["content"]))
            return next(script)
        async def complete(self, system, prompt):
            return "{}"
    hub.agent.llm = Model()
    try:
        hub.receive(Message("wechat", "peer", "q", "peer", "谭天扬", "你问一下🐢有没有去过", ts=time.time(), chat_title="谭天扬"))
        await asyncio.sleep(0.4)
        await hub.drain()
        hub.receive(Message("wechat", "turtle", "t1", "turtle", "潜行之龟", "怎么了？", ts=time.time(), chat_title="潜行之龟"))
        await asyncio.sleep(0.4)
        await hub.drain()
        mind = prompts[1]["mind"]
        assert any("环球影城" in t["todo"] for t in mind["open_threads"])
        recent = "\n".join(mind["recent"])
        assert "你问一下🐢有没有去过" in recent and "好 我问下" in recent and "答应了去问🐢" in recent
    finally:
        channel.allowed.discard("turtle")


async def test_messages_elsewhere_mid_turn_show_up_as_notifications(env):
    _, hub, store, channel = env
    _fast(hub)
    seen = []

    class Model:
        name = "m"
        calls = 0
        async def chat(self, messages, tools):
            Model.calls += 1
            seen.append(messages[-1]["content"])
            if Model.calls == 1:
                hub.stream.note("heard", "迟雯轩", "在吗 有急事", ("wechat", "chi"))
                return _call("read_chat", {}, "a")
            return _call("finish", {"reason": "ok"}, "b")
        async def complete(self, system, prompt):
            return "{}"
    hub.agent.llm = Model()
    hub.receive(Message("wechat", "peer", "q", "peer", "谭天扬", "hi", ts=time.time()))
    await asyncio.sleep(0.4)
    await hub.drain()
    assert any("这期间别的聊天来了消息" in s and "有急事" in s for s in seen)


async def test_stream_compacts_into_a_summary_and_survives_restart(env):
    _, hub, store, _ = env
    stream = Stream(store, window_chars=300)
    for i in range(40):
        stream.note("heard", "谭天扬", f"第{i}条 关于环球影城改期的消息")
    assert stream.needs_compaction()

    class Model:
        async def complete(self, system, prompt):
            assert "第0条" in prompt
            return "在和谭天扬商量环球影城改期。"
    assert await stream.compact(Model())
    again = Stream(store, window_chars=300)            # a restart
    ctx = again.context()
    assert ctx["earlier_summary"] == "在和谭天扬商量环球影城改期。"
    assert ctx["recent"][-1].endswith("第39条 关于环球影城改期的消息")
    assert not any("第0条" in line for line in ctx["recent"])
    assert sum(len(x) for x in ctx["recent"]) <= 400


def test_group_chatter_is_not_heard_but_mentions_are(env):
    _, hub, store, channel = env
    channel.allowed.add("g@chatroom")
    try:
        hub._hear(Message("wechat", "g@chatroom", "g1", "x", "某人", "随便聊聊", ts=time.time(), is_group=True, chat_title="群"))
        hub._hear(Message("wechat", "g@chatroom", "g2", "x", "某人", "@我 你怎么看", ts=time.time(), is_group=True,
                          mentions_me=True, chat_title="群"))
        recent = "\n".join(hub.stream.recent())
        assert "随便聊聊" not in recent and "某人：@我 你怎么看" in recent
    finally:
        channel.allowed.discard("g@chatroom")


async def test_group_memory_keeps_silent_chat_and_uses_a_stable_turn_boundary(env):
    client, hub, store, channel = env
    group = "memory@chatroom"
    key = ("wechat", group)
    channel.allowed.add(group)
    hub.agent.cfg.groups.mode = "observe"
    now = time.time()
    previous, trigger, later = [Message(*key, str(i), f"peer{i}", f"群友{i}", text, ts=now,
                                        is_group=True) for i, text in enumerate(("群友接了个梗", "你说哪个", "我再补一句"))]
    for message in (previous, trigger, later):
        hub.receive(message)
    scene = hub.agent.observe([trigger], False)
    assert [m["id"] for m in scene.data["history"]] == [previous.msg_id]
    assert [m["id"] for m in scene.data["incoming"]] == [trigger.msg_id]
    assert "群友接了个梗" not in "\n".join(hub.stream.recent())
    result = await client.get("/api/chat", params={"channel": key[0], "chat": key[1]})
    assert [m["msg_id"] for m in result.json()["short_term"]["recent"]] == ["0", "1", "2"]


async def test_conversation_summary_commits_only_when_generated_and_stays_in_its_chat(env):
    _, hub, store, _ = env
    memory = hub.agent.conversation
    hub.agent.cfg.agent.context_messages = 4
    now = time.time()
    key = ("wechat", "one@chatroom")
    for i in range(26):
        store.add(Message(*key, str(i), "p", "群友", f"旧讨论{i}", ts=now - 100 + i, is_group=True))

    class Model:
        async def complete(self, system, prompt):
            payload = json.loads(prompt)
            assert [m["text"] for m in payload["messages"]] == [f"旧讨论{i}" for i in range(22)]
            return '{"summary":"这群聊过一个改期问题"}'

    class Failed:
        async def complete(self, system, prompt):
            return "{}"

    await memory.compact(key, Failed())
    assert not memory.summary(key, now)
    await memory.compact(key, Model())
    memory = type(memory)(store, hub.agent.cfg)
    assert memory.summary(key, now) == "这群聊过一个改期问题"
    assert not memory.summary(("wechat", "another@chatroom"), now)
    assert len(store.recent(key, 100)) == 26
    next_message = Message(*key, "next", "p", "群友", "然后呢", ts=now, is_group=True)
    scene = hub.agent.observe([next_message], False)
    assert scene.data["earlier_conversation"] == "这群聊过一个改期问题"
    assert [m["id"] for m in scene.data["history"]] == ["22", "23", "24", "25"]


def test_backfill_seeds_an_empty_stream_once(env):
    _, hub, store, _ = env
    store.db.execute("DELETE FROM stream")
    now = time.time()
    store.add(Message("wechat", "peer", "b1", "peer", "谭天扬", "要是能咱们仨再一起去的话（", ts=now - 60, chat_title="谭天扬"))
    store.add(Message("wechat", "peer", "b2", "owner", "我", "那肯定去", ts=now - 30, outgoing=True, by_agent=True, chat_title="谭天扬"))
    store.add(Message("wechat", "g@chatroom", "b3", "x", "某人", "群里闲聊", ts=now - 20, is_group=True, chat_title="群"))
    assert Stream(store).backfill() == 2
    assert Stream(store).backfill() == 0
    recent = "\n".join(Stream(store).recent())
    assert "听到「谭天扬」：要是能咱们仨" in recent and "说「谭天扬」：那肯定去" in recent and "群里闲聊" not in recent


async def test_cat_mode_stays_on_until_turned_off(env):
    _, hub, store, channel = env
    hub.agent.cfg.wechat.cat_mode_enabled = True
    hub.agent.cfg.wechat.cat_mode_minutes = 0
    long_ago = time.time() - 5 * 3600
    hub.receive(Message("wechat", "peer", "c1", "peer", "潜行之龟", "开启猫娘呢", ts=long_ago))
    for i in range(80):      # a continuous conversation; the request scrolls far out of the recent window
        store.add(Message("wechat", "peer", f"n{i}", "peer", "潜行之龟", f"聊别的{i}", ts=long_ago + 60 + 220 * i))
    scene = hub.agent.observe([Message("wechat", "peer", "z", "peer", "潜行之龟", "在吗", ts=time.time())], False)
    assert scene.data.get("cat_mode")
    hub.receive(Message("wechat", "peer", "c2", "peer", "潜行之龟", "别喵了", ts=time.time() + 1))
    scene = hub.agent.observe([Message("wechat", "peer", "z2", "peer", "潜行之龟", "好", ts=time.time() + 2)], False)
    assert not scene.data.get("cat_mode")


async def test_review_sees_other_private_chats_from_the_mind(env):
    _, hub, store, channel = env
    _fast(hub)
    hub.agent.cfg.agent.self_review = True
    hub.stream.note("heard", "迟雯轩", "我今天痛晕了 别跟别人说", ("wechat", "chi"))
    hub.stream.note("heard", "谭天扬", "在吗", ("wechat", "peer"))
    seen = {}
    script = iter([_call("send_message", {"lines": ["在的"]}, "a"), _call("finish", {}, "b")])

    class Model:
        name = "m"
        async def chat(self, messages, tools):
            return next(script)
        async def complete(self, system, prompt):
            seen["review"] = json.loads(prompt)
            return '{"verdict":"send"}'
    hub.agent.llm = Model()
    hub.receive(Message("wechat", "peer", "q", "peer", "谭天扬", "在吗", ts=time.time(), chat_title="谭天扬"))
    await asyncio.sleep(0.4)
    await hub.drain()
    mind = [x for x in seen["review"]["looked_up"] if x.get("tool") == "mind"][0]["found"]
    assert any("痛晕了" in line for line in mind)
    assert not any("「谭天扬」" in line for line in mind)        # the chat being answered isn't "elsewhere"


async def test_daily_life_choice_sees_the_train_of_thought(env):
    _, hub, store, _ = env
    hub.stream.note("heard", "谭天扬", "要是能咱们仨再一起去的话（", ("wechat", "peer"))
    seen = {}

    class Model:
        name = "m"
        async def complete(self, system, prompt):
            seen["prompt"] = json.loads(prompt)
            return '{"activity":"phone","minutes":20,"note":"接着聊"}'
    hub.agent.llm = Model()
    await hub.life.choose()
    assert any("咱们仨" in line for line in seen["prompt"]["mind_recent"])


async def test_cat_mode_lapses_after_a_quiet_gap_but_not_mid_conversation(env):
    _, hub, store, _ = env
    cfg = hub.agent.cfg.wechat
    cfg.cat_mode_enabled, cfg.cat_mode_minutes, cfg.cat_mode_idle_hours = True, 0, 3
    now = time.time()
    hub.receive(Message("wechat", "peer", "c1", "peer", "桐.", "ok？ 那你能陪我扮演小猫娘吗", ts=now - 12 * 3600))
    store.add(Message("wechat", "peer", "c2", "peer", "桐.", "（摸摸头）", ts=now - 12 * 3600 + 60))
    scene = hub.agent.observe([Message("wechat", "peer", "c3", "peer", "桐.", "小猫娘都干些什么", ts=now)], False)
    assert not scene.data.get("cat_mode")                    # 12 quiet hours later: not sprung on them
    hub.receive(Message("wechat", "peer", "c4", "peer", "桐.", "开启猫娘呢", ts=now + 1))
    for i in range(30):                                      # a long, lively session
        store.add(Message("wechat", "peer", f"l{i}", "peer", "桐.", f"玩{i}", ts=now + 60 * (i + 1)))
    later = now + 60 * 31
    assert hub.agent.observe([Message("wechat", "peer", "c5", "peer", "桐.", "嘿嘿", ts=later)], False).data.get("cat_mode")
    from twin import cat_mode
    assert cat_mode.command(Message("wechat", "peer", "c6", "peer", "桐.", "不要猫娘", ts=later)) == "off"


async def test_saying_let_me_check_means_checking(env):
    _, hub, store, channel = env
    _fast(hub)
    hub.agent.cfg.agent.web_access = True
    script = iter([
        _call("send_message", {"lines": ["真通过了？我看看"]}, "a"),
        _call("finish", {"reason": "等他发证明"}, "b"),                     # refused once
        _call("recall", {"query": "黎曼猜想 Lean"}, "c"),
        _call("send_message", {"lines": ["哦 是 Lean 验证过了 同行评议还没完"]}, "d"),
        _call("finish", {"reason": "看完说了"}, "e"),
    ])
    nudges = []

    class Model:
        name = "m"
        async def chat(self, messages, tools):
            if messages[-1]["role"] == "tool" and "现在真去看" in messages[-1]["content"]:
                nudges.append(messages[-1]["content"])
            return next(script)
        async def complete(self, system, prompt):
            return "{}"
    hub.agent.llm = Model()
    hub.receive(Message("wechat", "peer", "q", "peer", "桐.", "lean做的", ts=time.time()))
    await asyncio.sleep(0.5)
    await hub.drain()
    assert len(nudges) == 1
    assert [t for c, t, _ in channel.sent] == ["真通过了？我看看", "哦 是 Lean 验证过了 同行评议还没完"]
