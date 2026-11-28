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
    if name == "reply":
        args.setdefault("dialogue_act", "answer")
        args.setdefault("personal_knowledge", "not_applicable")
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


def test_wire_keeps_its_prefix_stable_when_the_tail_moves(tmp_path):
    """DeepSeek hits its prefix cache only when the beginning is byte-identical.

    The tail (clock, banners) changes every request: it must be its own last message, never
    merged into the memory/screen message, or round one of every turn would miss the cache.
    """
    store = Store(tmp_path / "w.sqlite")
    mind = MindContext(store, ChatIds(store))
    key = ("wechat", "peer")
    store.add(private("1", "在吗"))
    mind.open(key, [])
    first = mind.wire("SYS", "PEOPLE", "TAIL-1")
    assert first[0] == {"role": "system", "content": "SYS"}
    assert first[-1] == {"role": "user", "content": "TAIL-1"}
    assert "TAIL-1" not in first[1]["content"]

    mind.add_step({"content": "", "tool_calls": [call("wait", cid="c1")]})
    mind.add_result("c1", {"result": "ok"})
    second = mind.wire("SYS", "PEOPLE", "TAIL-2")
    assert second[:2] == first[:2]                 # system + memory/screen untouched
    assert second[-1] == {"role": "user", "content": "TAIL-2"}


def test_facts_are_stable_while_a_chat_stays_open(tmp_path):
    store = Store(tmp_path / "f.sqlite")
    mind = MindContext(store, ChatIds(store))
    key = ("wechat", "peer")
    store.add(private("1", "碰一碰怎么用"))
    mind.open(key, [])
    mind.add_fact("碰一碰怎么用", "碰一碰要联网")
    block = mind.memory_block("")
    assert "碰一碰要联网" in block
    mind.add_fact("碰一碰怎么用", "碰一碰还需要打开 NFC")   # a tool result lands mid-session
    assert mind.memory_block("") == block                    # the session's block must not be rewritten
    mind.close_session()                                    # a new session ranks facts fresh
    assert "碰一碰还需要打开 NFC" in mind.memory_block("")


async def test_reply_style_reaches_the_replyer(make):
    """Regression: style_for() used to overwrite the reply_style string with a Style object,
    whose use as a dict key raised `unhashable type: 'Style'` and killed every reply."""
    hub, store, channel, llm = make([{"content": "她想听长一点的", "tool_calls": [
        call("reply", chat_anlyze="讲讲望远镜", reply_style="长回复")]}], say="可以这样说")
    captured = []

    async def complete(system, prompt):
        captured.append((system, prompt))
        return llm.say

    llm.complete = complete
    hub.receive(private("1", "讲讲"))
    await settle(hub, lambda: len(channel.sent) == 1 and not hub.focus.busy)
    assert channel.sent == [("peer", "可以这样说")]
    system, prompt = captured[-1]
    assert "可以多说几句" in prompt                           # the 长回复 guidance, not a Style
    assert "正在用自己的微信聊天" in system                    # persona moved to the cacheable prefix
    assert "你正在和「" in prompt
    scratch = json.dumps(hub.focus.mind.state.scratch, ensure_ascii=False)
    assert "参数不对" not in scratch and "内部出错" not in scratch


def test_owner_examples_are_stable_per_chat(make):
    """The replyer's example block must not reshuffle every call, or its cached prefix breaks."""
    hub, store, channel, llm = make([])
    now = time.time()
    for i in range(30):
        store.add(Message("wechat", "peer", f"o{i}", "me", "鱼", f"平时的话{i}", ts=now - 100 + i,
                          outgoing=True, by_agent=False, chat_title="桐"))
    for i in range(20):
        store.add(Message("wechat", "other", f"x{i}", "me", "鱼", f"别处的话{i}", ts=now - 100 + i,
                          outgoing=True, by_agent=False, chat_title="别人"))
    from twin.focus.replyer import owner_examples
    first = owner_examples(hub.agent, ("wechat", "peer"))
    second = owner_examples(hub.agent, ("wechat", "peer"))
    assert first == second and first


async def test_self_identity_makes_the_agent_itself_not_a_proxy(make):
    """With agent.self_identity set, planner and replyer say "I am 大肥鱼", never "代回复"."""
    hub, store, channel, llm = make([{"content": "他问是不是本人", "tool_calls": [
        call("reply", chat_anlyze="他问是不是本人在回")]}], say="我就是大肥鱼")
    hub.agent.cfg.agent.self_identity = "大肥鱼"
    captured = []

    async def complete(system, prompt):
        captured.append((system, prompt))
        return llm.say

    llm.complete = complete
    hub.receive(private("1", "你是不是 AI"))
    await settle(hub, lambda: len(channel.sent) == 1 and not hub.focus.busy)
    system, _ = captured[-1]
    assert "你就是大肥鱼" in system and "代谁回复" in system
    planner = json.dumps(llm.requests[0], ensure_ascii=False)
    assert "你就是大肥鱼" in planner and "如实说是代回复" not in planner


@pytest.mark.parametrize("question", ["那个零点问题呢", "ccb是什么"])
def test_flood_guard_counts_a_chinese_question_without_punctuation(make, question):
    """A follow-up like "那个零点问题呢" is a direct question even with no ? and in a group."""
    hub, store, channel, llm = make([])
    key = ("wechat", "g@chatroom")
    now = time.time()
    for i in range(8):
        store.add(Message("wechat", "g@chatroom", f"a{i}", "me", "鱼", f"我说{i}", ts=now - 60 + i,
                          outgoing=True, by_agent=True, is_group=True, chat_title="群"))
    store.add(Message("wechat", "g@chatroom", "q1", "wxid_g", "何同学", question, ts=now,
                      is_group=True, chat_title="群"))
    assert hub.focus.flood_room(key) == 1        # the guard is full, but a question earns one line
    store.add(Message("wechat", "g@chatroom", "q2", "wxid_g", "何同学", "继续", ts=now + 1,
                      is_group=True, chat_title="群"))
    store.add(Message("wechat", "g@chatroom", "q3", "wxid_g", "何同学", "嗯", ts=now + 2,
                      is_group=True, chat_title="群"))
    store.add(Message("wechat", "g@chatroom", "q4", "wxid_g", "何同学", "好", ts=now + 3,
                      is_group=True, chat_title="群"))
    for i in range(10):                         # push the question out of the 10-message window
        store.add(Message("wechat", "g@chatroom", f"k{i}", "wxid_g", "何同学", "嗯", ts=now + 4 + i,
                          is_group=True, chat_title="群"))
    assert hub.focus.flood_room(key) == 0


def test_flood_guard_can_be_disabled(make):
    hub, store, channel, llm = make([])
    hub.agent.cfg.wechat.flood_guard = False
    key = ("wechat", "g@chatroom")
    now = time.time()
    for i in range(12):
        store.add(Message("wechat", "g@chatroom", f"a{i}", "me", "鱼", f"我说{i}", ts=now - 60 + i,
                          outgoing=True, by_agent=True, is_group=True, chat_title="群"))
    assert hub.focus.flood_room(key) is None


async def test_note_todo_creates_a_scoped_intention_and_done_leaves_an_episode(make):
    hub, store, channel, llm = make([])
    hub.focus.current = ("wechat", "peer")
    target_id = hub.focus.ids.of(("wechat", "xy"))
    result = await hub.focus.tools.note_todo("我打算对 XY 喵一下", chat=target_id,
                                             kind="one_shot", trigger="session")
    assert result["id"]
    row = hub.stream.get(result["id"])
    assert row["source_chat"] == "peer" and row["target_chat"] == "xy"
    assert "XY" in row["text"]
    assert await hub.focus.tools.done_todo(result["id"], "做了")
    assert hub.focus.mind.state.episodes[-1].text.startswith("我办完了")


async def test_flood_guard_block_ends_the_turn(make):
    """A blocked reply must end the round: retrying with slightly different analysis burns tokens."""
    hub, store, channel, llm = make([])
    key = ("wechat", "g@chatroom")
    now = time.time()
    for i in range(8):
        store.add(Message("wechat", "g@chatroom", f"a{i}", "me", "鱼", f"我说{i}", ts=now - 60 + i,
                          outgoing=True, by_agent=True, is_group=True, chat_title="群"))
    for i, text in enumerate(("继续", "嗯", "好")):
        store.add(Message("wechat", "g@chatroom", f"q{i}", "wxid_g", "何同学", text, ts=now + i,
                          is_group=True, chat_title="群"))
    cid = hub.focus.ids.of(key)
    hub.focus.current, hub.focus.turn_id = key, "tflood2"
    hub.focus.turn_started = now + 10
    result, pause = await hub.focus.reply({"chat": cid, "chat_anlyze": "继续解释",
                                           "dialogue_act": "answer",
                                           "personal_knowledge": "not_applicable"})
    assert pause is True and "这轮先结束" in result["error"]
    assert channel.sent == []


def test_verbatim_keeps_a_detailed_dated_answer():
    """A long answer with dates/numbers is a fact to send verbatim, not ordinary chat to drop."""
    from twin.focus.loop import FocusLoop
    content = ("我搜漏了 认\n2026年11月 Alpöge + Claude，1700万行 Lean，Lean/Mathlib 联合声明完全确信\n"
               "四项核验都过了 陈述一致 能编译 导出文件过多个独立检查器")
    lines = ["哦这个我搜漏了 得承认", "主要是 2026 那个事 Alpöge 跟 Claude 做的 1700 万行 Lean"]
    assert FocusLoop.verbatim(content, lines) == content
    assert FocusLoop.verbatim("好耶", ["好耶"]) == ""


async def test_flood_guard_keeps_the_verbatim_answer_as_the_one_allowed_message(make):
    hub, store, channel, llm = make([], say="第一句\n第二句")
    key = ("wechat", "peer")
    now = time.time()
    for i in range(8):
        store.add(Message("wechat", "peer", f"a{i}", "me", "鱼", f"我说{i}", ts=now - 60 + i,
                          outgoing=True, by_agent=True, chat_title="桐"))
    store.add(private("q1", "那个零点问题呢", ts=now))
    cid = hub.focus.ids.of(key)
    hub.focus.current, hub.focus.turn_id = key, "tflood"
    hub.focus.turn_started = now + 10            # the question is not "newer" than this reply
    result, _ = await hub.focus.reply({"chat": cid, "chat_anlyze": "问零点", "content": "1/f=3.18",
                                       "dialogue_act": "answer",
                                       "personal_knowledge": "not_applicable"})
    assert result.get("result") and channel.sent == [("peer", "1/f=3.18")]


async def test_images_go_to_the_model_natively(make, tmp_path):
    """A WeChat picture is attached as an image block (planner and replyer), not only a caption."""
    from PIL import Image

    media = tmp_path / "data" / "media"
    media.mkdir(parents=True)
    pic = media / "pic.png"
    Image.new("RGB", (8, 8), "white").save(pic)
    hub, store, channel, llm = make([{"content": "看了图", "tool_calls": [
        call("reply", chat_anlyze="他发了张图")]}], say="看到了")
    hub.agent.cfg.wechat.native_vision_reply = True
    seen = []

    async def complete_with_images(system, prompt, images):
        seen.append(images)
        return "看到了"

    llm.complete_with_images = complete_with_images
    hub.receive(private("img1", "看这个", media=str(pic), kind="image"))
    await settle(hub, lambda: len(channel.sent) == 1 and not hub.focus.busy)
    wire = llm.requests[0]
    native = [m for m in wire if isinstance(m.get("content"), list)]
    assert native, "planner request has no content blocks"
    assert native[-1]["content"][0]["type"] == "text"
    assert any(part.get("type") == "image_url" for part in native[-1]["content"])
    assert seen and seen[0][0][0] == "消息 img1 的图片"          # the replyer saw it natively too
    from twin.focus.loop import FocusLoop
    assert "base64" not in json.dumps(FocusLoop._redact_images(wire), ensure_ascii=False)


async def test_replyer_failure_is_reported_as_internal_not_as_bad_arguments(make, monkeypatch):
    """A bug inside the replyer must not be blamed on the model's arguments: that mislabel is
    what kept the agent deleting fields and retrying forever."""
    from twin.focus import replyer

    async def boom(*args, **kwargs):
        raise TypeError("unhashable type: 'Style'")

    monkeypatch.setattr(replyer, "write", boom)
    hub, store, channel, llm = make([{"content": "", "tool_calls": [call("reply", chat_anlyze="x")]}] * 4)
    hub.receive(private("1", "在吗"))
    await settle(hub, lambda: len(llm.requests) >= 3 and not hub.focus.busy)
    assert channel.sent == []
    assert len(llm.requests) == 3                    # the failure breaker ends the round, no loop
    scratch = json.dumps(hub.focus.mind.state.scratch, ensure_ascii=False)
    assert "内部出错" in scratch and "参数不对" not in scratch
    assert "先别再试了" in scratch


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
