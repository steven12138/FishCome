"""The focus loop's mechanics with a scripted model (no network)."""
import asyncio
import json
import time

import pytest

from twin.agent import Agent
from twin.config import Config
from twin.events import Message
from twin.focus.context import ChatIds, MindContext
from twin.focus.debounce import Debouncer
from twin.hub import Hub
from twin.memory.store import Store


class Channel:
    name = "wechat"

    def __init__(self, store):
        self.sent, self.images, self.store = [], [], store
        self.n = 0

    def allows(self, chat_id):
        return True

    async def send(self, target, text, by_agent=True):
        self.n += 1
        self.sent.append((target.chat_id, text))
        return Message("wechat", target.chat_id, f"s{self.n}", "me", "鱼", text, ts=time.time(), outgoing=True,
                       by_agent=True, is_group=target.is_group, chat_title=target.chat_title)

    async def send_image(self, target, path, by_agent=True, caption=""):
        self.images.append((target.chat_id, str(path)))
        self.n += 1
        return Message("wechat", target.chat_id, f"i{self.n}", "me", "鱼", caption, ts=time.time(), outgoing=True,
                       by_agent=True, kind="image", media=str(path))


class Script:
    """Planner steps are popped from `steps`; replyer/compaction calls return `say`/`summary`."""

    name = "script"

    def __init__(self, steps, say="好耶", summary=None):
        self.steps, self.say, self.summary = list(steps), say, summary
        self.requests = []

    async def chat(self, messages, tools=None):
        self.requests.append(messages)
        # Wire must be valid: every assistant tool call followed by its results.
        for i, m in enumerate(messages):
            if m["role"] == "assistant" and m.get("tool_calls"):
                ids = [c["id"] for c in m["tool_calls"]]
                after = [x.get("tool_call_id") for x in messages[i + 1:i + 1 + len(ids)]]
                assert after == ids, f"tool results must follow their call: {after} vs {ids}"
        step = self.steps.pop(0) if self.steps else {"content": "没事了"}
        if callable(step):
            step = step()
        return step

    async def complete(self, system, prompt):
        if self.summary is not None and "五个字段" in system:
            return json.dumps(self.summary, ensure_ascii=False)
        return self.say


def call(name, cid="call1", **args):
    return {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}


@pytest.fixture
def make(tmp_path, monkeypatch):
    hubs = []

    def build(steps, **kw):
        cfg = Config(tmp_path, {})
        cfg.agent.loop = "focus"
        cfg.agent.dry_run = False
        cfg.agent.owner_name = "鱼"
        cfg.agent.python_tools = False
        store = Store(tmp_path / "t.sqlite")
        channel = Channel(store)
        llm = Script(steps, **kw)
        hub = Hub(Agent(cfg, store, llm), [channel])
        hub.focus.llm = llm
        monkeypatch.setattr("twin.rhythm.Rhythm.gap", lambda self, text, style: 0.0)
        hubs.append(hub)
        return hub, store, channel, llm
    yield build
    for hub in hubs:
        hub.focus.closed = True
        if hub.focus.task:
            hub.focus.task.cancel()


def private(msg_id, text, ts=None, **kw):
    return Message("wechat", "peer", msg_id, "wxid_peer", "桐", text, ts=ts or time.time(), chat_title="桐", **kw)


async def settle(hub, until, timeout=8.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if until():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("loop did not get there")


def test_debounce_profiles():
    d = Debouncer()
    d.observe(author="a", arrival=100.0, now=100.0)               # quiet open: 2 s
    assert d.deadline == 102.0
    d.observe(author="a", arrival=101.0, now=101.0)               # same author: +2 s
    assert d.deadline == 103.0
    d.observe(author="b", arrival=101.5, now=101.5, is_pure_emoji=True)  # sticker never extends
    assert d.deadline == 102.0
    g = Debouncer()
    g.observe(author="a", arrival=0.0, now=0.0, is_group=True, at_me=True)
    assert g.deadline == 2.0                                        # @ caps the wait at 2 s in groups
    d.consume()
    assert d.deadline is None and d.last_author == "b"


async def test_private_message_gets_one_reply_through_replyer(make):
    hub, store, channel, llm = make([{"content": "她在问我", "tool_calls": [
        call("reply", chat_anlyze="桐问我在不在", reply_style="简短表达")]}], say="在的\n刚醒")
    m = private("1", "在吗")
    hub.receive(m)
    await settle(hub, lambda: len(channel.sent) == 2)
    assert channel.sent == [("peer", "在的"), ("peer", "刚醒")]
    first = llm.requests[0]
    assert first[0]["role"] == "system" and "鱼" in first[0]["content"]
    # The persona is in the system prompt once and nowhere else in the request.
    persona_hits = sum(m["content"].count("关于你：") for m in first)
    assert persona_hits == 1
    assert "[屏幕]" in first[1]["content"] and "在吗" in first[1]["content"]


async def test_stale_draft_is_held_and_newer_lines_follow_tool_results(make):
    hub, store, channel, llm = make([])
    newer = private("2", "算了 你先忙", ts=time.time() + 1)

    def reply_then_new_message():
        store.add(newer)                       # arrives while the reply is being written
        return {"content": "", "tool_calls": [call("reply", chat_anlyze="问在不在")]}
    llm.steps = [reply_then_new_message, {"content": "她说先忙", "tool_calls": [call("wait", cid="call2")]}]
    m = private("1", "在吗")
    hub.receive(m)
    await settle(hub, lambda: len(llm.requests) >= 2 and not hub.focus.busy)
    assert channel.sent == []                                   # the draft was held back
    second = json.dumps(llm.requests[1], ensure_ascii=False)
    assert "这条没发" in second and "算了 你先忙" in second


async def test_wait_with_seconds_schedules_another_look(make):
    hub, store, channel, llm = make([{"content": "", "tool_calls": [call("wait", seconds=5)]}])
    m = private("1", "嗯")
    hub.receive(m)
    await settle(hub, lambda: hub.focus.wait_until is not None)
    assert hub.focus.wait_key == ("wechat", "peer")
    assert hub.focus.wait_until - time.time() > 3


async def test_takeover_blocks_reply(make):
    hub, store, channel, llm = make([{"content": "", "tool_calls": [call("reply", chat_anlyze="x")]}])
    m = private("1", "在吗")
    store.mute(("wechat", "peer"), time.time() + 600)
    hub.receive(m)
    await settle(hub, lambda: len(llm.requests) >= 2 or (llm.requests and not hub.focus.busy))
    assert channel.sent == []
    assert "主人接管" in json.dumps(llm.requests[-1], ensure_ascii=False) or not channel.sent


async def test_bad_tool_and_bad_arguments_return_errors_not_crashes(make):
    hub, store, channel, llm = make([
        {"content": "", "tool_calls": [call("nonexistent"), {"id": "c2", "type": "function",
                                                             "function": {"name": "reply", "arguments": "{oops"}}]},
        {"content": "算了"}])
    m = private("1", "hi")
    hub.receive(m)
    await settle(hub, lambda: len(llm.requests) >= 2 and not hub.focus.busy)
    text = json.dumps(llm.requests[1], ensure_ascii=False)
    assert "没有这个工具" in text and "不是合法 JSON" in text


async def test_chat_history_tool_reads_older_messages(make):
    hub, store, channel, llm = make([])
    for i in range(60):
        store.add(private(f"h{i}", f"老消息{i}" if i != 3 else "黄尚禹发的那张图是猫娘", ts=time.time() - 1000 + i))
    llm.steps = [{"content": "", "tool_calls": [call("chat_history", query="猫娘")]}, {"content": "看到了"}]
    m = private("x", "你看看聊天记录")
    hub.receive(m)
    await settle(hub, lambda: len(llm.requests) >= 2 and not hub.focus.busy)
    assert "黄尚禹发的那张图是猫娘" in json.dumps(llm.requests[1], ensure_ascii=False)


def test_mind_switch_condenses_scratch_into_episode_and_facts(tmp_path):
    store = Store(tmp_path / "m.sqlite")
    ids = ChatIds(store)
    mind = MindContext(store, ids)
    a, b = ("wechat", "a@chatroom"), ("wechat", "b")
    store.add(Message("wechat", "a@chatroom", "1", "x", "小X", "碰一碰断网能用吗", is_group=True, chat_title="群A"))
    store.add(Message("wechat", "b", "2", "b", "小B", "在吗", chat_title="小B"))
    mind.open(a, [])
    mind.add_step({"content": "要查一下碰一碰", "tool_calls": [call("web_search", query="支付宝碰一碰 断网")]})
    mind.add_result("call1", {"answer": "碰一碰需要联网才能完成支付", "sources": [{"url": "https://example.com"}]})
    mind.add_step({"content": "", "tool_calls": [call("reply", cid="call2", chat_anlyze="x")]})
    mind.add_result("call2", {"result": "已发出", "lines": ["要联网的"]})
    mind.open(b, [])                           # switching chats closes the session in A
    assert mind.state.scratch == []
    episode = mind.state.episodes[-1]
    assert episode.chat == "群A" and "说了：要联网的" in episode.text
    assert mind.state.facts and "联网" in mind.state.facts[-1].conclusion
    assert "小B" in mind.screen_text and "碰一碰" not in mind.screen_text
    store.add(Message("wechat", "b", "3", "b", "小B", "碰一碰你知道吗", chat_title="小B"))
    mind.open(b, [store.recent(b, 1)[-1]])     # same chat: the new line goes to scratch
    block = mind.memory_block("")
    assert "碰一碰需要联网" in block           # relevant fact comes back
    wire = mind.wire("SYS", "", "TAIL")
    assert wire[0] == {"role": "system", "content": "SYS"} and wire[-1]["content"].endswith("TAIL")


async def test_fold_episodes_into_five_part_summary(tmp_path):
    store = Store(tmp_path / "f.sqlite")
    mind = MindContext(store, ChatIds(store))
    from twin.focus.context import Episode
    mind.state.episodes = [Episode(time.time() - 100 + i, "群A", "聊了很多" * 30) for i in range(60)]
    assert mind.needs_fold()
    summary = {"topics": ["群A 在聊碰一碰"], "background": [], "progress": [], "pending": ["答应桐查资料"],
               "agreements": []}
    assert await mind.fold(Script([], summary=summary))
    assert len(mind.state.episodes) == 12 and mind.state.summary["pending"] == ["答应桐查资料"]
    assert "答应桐查资料" in mind.memory_block("")
    mind.save()
    again = MindContext(store, ChatIds(store))
    assert again.state.summary["topics"] == ["群A 在聊碰一碰"]


def test_emoji_pick_by_feeling(tmp_path):
    from twin.focus import emoji
    media = tmp_path / "media"
    media.mkdir()
    store = Store(tmp_path / "e.sqlite")
    for i, desc in enumerate(["薄荷绿头发的卡通人物闭眼捂脸，显得委屈害羞", "小猫开心地转圈"]):
        path = media / f"{i}.jpg"
        from PIL import Image
        Image.new("RGB", (40, 40), "white").save(path)
        store.add(Message("wechat", "g", str(i), "x", "x", desc, kind="sticker", media=str(path)))
    found = emoji.pick(store, media, "委屈捂脸")
    assert found and found[0].endswith("0.jpg")
    assert emoji.pick(store, media, "量子力学") is None
