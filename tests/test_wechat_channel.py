import asyncio
import time

import pytest

from twin.channels.base import DeliveryError
from twin.channels.wechat import WeChat, chunk_text, to_event
from wxkit.native import NativeError, SessionRow, WeChatNative, NativeMessage, Receipt, SessionInfo
from twin.config import Config
from twin.events import Message
from twin.memory.store import Store


class FakeNative:
    owner = "owner"

    def __init__(self, messages=(), unread=0):
        self.messages = list(messages)
        self.sent = []
        self.unread = unread

    def ensure_process(self):
        return 1, 0

    def verified_accounts(self):
        return set()

    def resolve(self, names):
        return ["peer"]

    def display_name(self, user):
        return {"peer": "小P", "owner": "我"}.get(user, user)

    def session_rows(self, chats):
        if "peer" not in chats:
            return {}
        last = max((message.local_id for message in self.messages), default=0)
        return {"peer": SessionInfo(100 + last, last, 1)}

    def session_list(self, limit=300):
        last = max((message.local_id for message in self.messages if message.chat == "peer"), default=0)
        rows = [SessionRow("peer", self.unread, 100 + last, last, 1, "", "")]
        for chat in ("stranger_x", "123@openim", "999@chatroom"):
            mine = [m.local_id for m in self.messages if m.chat == chat]
            if mine:
                rows.append(SessionRow(chat, len(mine), 100 + max(mine), max(mine), 1, "", ""))
        return rows

    _private_chat = staticmethod(WeChatNative._private_chat)

    def read_new(self, chat, after, limit=100):
        return [message for message in self.messages if message.local_id > after
                and message.chat == chat]

    def history(self, chat, limit):
        return self.messages[-limit:]

    def send(self, chat, text):
        self.sent.append((chat, text))
        local_id = 100 + len(self.sent)
        self.messages.append(NativeMessage(chat, local_id, time.time() * 1000, text,
                                           self.owner, chat))
        return Receipt(local_id, time.time(), True, True)

    def close(self):
        pass


class FakeInbox:
    def __init__(self):
        self.messages = []
        self.typing = []

    def receive(self, message):
        self.messages.append(message)

    def owner_typing(self, key, minutes=None):
        self.typing.append(key)


@pytest.fixture
def channel(tmp_path, monkeypatch):
    cfg = Config(tmp_path, {})
    cfg.agent.owner_name = "我"
    cfg.wechat.reply_chats = ["小P"]
    cfg.wechat.backfill = 0
    cfg.wechat.max_chars = 140
    store = Store(tmp_path / "messages.sqlite3")
    native = FakeNative([NativeMessage("peer", 5, 1_700_000_000_000, "在吗", "peer", "owner")])
    channel = WeChat(cfg, store, native=native)
    channel._init_native()
    yield channel, native, store
    store.db.close()


def test_chunk_text_prefers_sentence_ends_and_bounds():
    text = "第一句。" * 30
    chunks = chunk_text(text, 20)
    assert all(0 < len(chunk) <= 20 for chunk in chunks)
    assert "".join(chunks) == text
    assert chunks[0].endswith("。")


async def test_poll_reads_only_new_rows_and_maps_direction(channel):
    channel, native, _ = channel
    inbox = FakeInbox()
    native.messages.append(NativeMessage("peer", 6, 1_700_000_001_000, "周日吧",
                                         "peer", "owner"))
    await channel._poll(inbox)
    assert [message.msg_id for message in inbox.messages] == ["6"]
    message = inbox.messages[0]
    assert not message.outgoing and message.sender_name == "小P"
    assert channel.cursors["peer"] == 6

    await channel._poll(inbox)
    assert len(inbox.messages) == 1


async def test_owner_row_is_outgoing_and_agent_echo_is_marked(channel):
    channel, native, _ = channel
    native.messages.append(NativeMessage("peer", 7, 1_700_000_002_000, "我自己回",
                                         "owner", "peer"))
    message = to_event(native.messages[-1], "wechat", "owner", "小P", "我")
    assert message.outgoing and not message.by_agent

    echo = to_event(native.messages[-1], "wechat", "owner", "小P", "我", agent_ids={7})
    assert echo.outgoing and echo.by_agent


async def test_send_splits_long_bubbles_and_stores_every_piece(channel):
    channel, native, store = channel
    returned = await channel.send(
        Message("wechat", "peer", "5", "peer", "小P", "在吗", outgoing=False),
        "这是一段很长的回复。" * 30)
    assert returned.outgoing and returned.by_agent
    assert len(native.sent) >= 3
    assert all(len(text) <= 140 for _, text in native.sent)
    stored = store.recent(("wechat", "peer"), 20)
    assert len(stored) == len(native.sent)
    assert all(message.outgoing and message.by_agent for message in stored)
    assert channel.cursors["peer"] == 5
    native.messages.append(NativeMessage("peer", 6, time.time() * 1000, "与此同时", "peer", "owner"))
    inbox = FakeInbox()
    await channel._poll(inbox)
    assert any(m.msg_id == "6" and not m.outgoing for m in inbox.messages)
    assert all(m.by_agent for m in inbox.messages if m.outgoing)
    assert channel.cursors["peer"] == 100 + len(native.sent)
    assert channel.agent_ids["peer"] == set()


async def test_text_reply_to_a_sticker_does_not_inherit_its_picture(channel):
    channel, native, store = channel
    sticker = Message("wechat", "peer", "5", "peer", "小P", "捂脸", kind="sticker", media="/tmp/sticker.jpg")
    receipt = await channel.send(sticker, "好呀")
    assert receipt.kind == "text" and receipt.media == ""
    assert all(m.media == "" for m in store.recent(("wechat", "peer"), 5) if m.outgoing)


async def test_private_scope_reads_new_people_but_not_ads_or_unlisted_groups(channel):
    channel, native, _ = channel
    assert channel.config.scope == "private"
    inbox = FakeInbox()
    for chat, text in (("stranger_x", "人呢"), ("123@openim", "优惠券"), ("999@chatroom", "群里聊天")):
        native.messages.append(NativeMessage(chat, 40, 1_700_000_002_000, "早就有的", chat, "owner"))
        native.messages.append(NativeMessage(chat, 41, 1_700_000_003_000, text, chat, "owner"))
    await channel._poll(inbox)
    # A chat that just showed up: only its unread tail counts as new (2 unread here).
    assert [(m.chat_id, m.text) for m in inbox.messages] == [("stranger_x", "早就有的"), ("stranger_x", "人呢")]
    assert channel.allows("stranger_x") and not channel.allows("123@openim")
    assert not channel.allows("999@chatroom")
    channel.config.scope = "list"
    assert not channel.allows("stranger_x") and channel.allows("peer")


async def test_unreadable_chat_keeps_retrying_and_never_skips(channel, monkeypatch):
    channel, native, _ = channel
    from wxkit.native import NativeError
    calls = []

    def broken(chat, after, limit=100):
        calls.append(chat)
        raise NativeError("not in list")
    monkeypatch.setattr(native, "read_new", broken)
    native.messages.append(NativeMessage("peer", 6, 1_700_000_001_000, "x", "peer", "owner"))
    inbox = FakeInbox()
    await channel._poll(inbox)
    await channel._poll(inbox)            # inside the back-off window: no second attempt
    assert calls == ["peer"] and "peer" in channel.failures
    for _ in range(6):
        channel.failures["peer"] = (channel.failures["peer"][0], 0)
        await channel._poll(inbox)
    assert channel.cursors["peer"] == 5 and channel.failures["peer"][0] == 7   # still waiting, not skipped


def test_startup_reads_messages_left_unread(tmp_path, monkeypatch):
    cfg = Config(tmp_path, {})
    cfg.wechat.reply_chats = ["小P"]
    store = Store(tmp_path / "m.sqlite3")
    native = FakeNative([NativeMessage("peer", 4, 1_700_000_000_000, "早", "peer", "owner"),
                         NativeMessage("peer", 5, 1_700_000_000_500, "人呢", "peer", "owner")], unread=2)
    channel = WeChat(cfg, store, native=native)
    channel._init_native()
    assert channel.cursors["peer"] == 3          # both unread messages will be read and answered
    store.db.close()


async def test_first_login_imports_recent_history_without_answering(tmp_path):
    cfg = Config(tmp_path, {})
    cfg.wechat.scope = "all"
    store = Store(tmp_path / "m.sqlite3")
    native = FakeNative([NativeMessage("peer", 5, 1_700_000_000_000, "以前的话", "peer", "owner")])
    channel = WeChat(cfg, store, native=native)
    channel._init_native()
    await channel._prime_history()
    assert [message.text for message in store.recent(("wechat", "peer"), 10)] == ["以前的话"]
    assert channel.cursors["peer"] == 5
    assert native.sent == []
    await channel._prime_history()
    assert len(store.recent(("wechat", "peer"), 10)) == 1
    store.db.close()


async def test_first_read_mirrors_loaded_history_without_answering(channel):
    channel, native, store = channel
    native.messages[:0] = [NativeMessage("peer", 3, 1_699_999_999_000, "以前的话", "owner", "peer")]
    native.messages.append(NativeMessage("peer", 6, 1_700_000_001_000, "新消息", "peer", "owner"))
    inbox = FakeInbox()
    await channel._poll(inbox)
    assert [m.text for m in inbox.messages] == ["新消息"]                 # only the new one is answered
    assert {m.text for m in store.recent(("wechat", "peer"), 10)} >= {"以前的话", "在吗"}  # history mirrored


async def test_first_poll_after_restart_does_not_skip_saved_backlog(channel):
    ch, native, _ = channel
    native.messages.append(NativeMessage("peer", 6, 1_700_000_001_000, "重启前的来信", "peer", "owner"))
    ch._init_native()
    inbox = FakeInbox()
    await ch._poll(inbox)
    assert [m.msg_id for m in inbox.messages] == ["6"]


async def test_retry_editor_failure_once_and_preserve_draft(channel, monkeypatch):
    ch, native, _ = channel
    original = native.send
    attempts = []

    def retry_once(chat, text):
        attempts.append(text)
        if len(attempts) == 1:
            raise NativeError("无法唯一定位微信聊天输入框")
        return original(chat, text)

    target = Message("wechat", "peer", "5", "peer", "小P", "在吗")
    monkeypatch.setattr(native, "send", retry_once)
    assert (await ch.send(target, "你好")).outgoing and attempts == ["你好", "你好"]
    assert native.sent == [("peer", "你好")]

    def draft(chat, text):
        attempts.append(text)
        raise NativeError("NATIVE_ABORT A draft or other sendable content is already present")

    monkeypatch.setattr(native, "send", draft)
    with pytest.raises(DeliveryError) as error:
        await ch.send(target, "草稿")
    assert error.value.code == "draft" and attempts.count("草稿") == 1


async def test_unconfirmed_send_is_not_repeated_or_recorded_as_delivered(channel, monkeypatch):
    ch, native, store = channel
    calls = []

    def weak_receipt(chat, text):
        calls.append(text)
        return Receipt(101, time.time(), True, False)

    monkeypatch.setattr(native, "send", weak_receipt)
    with pytest.raises(DeliveryError) as error:
        await ch.send(Message("wechat", "peer", "5", "peer", "小P", "在吗"), "你好")
    assert error.value.code == "unconfirmed" and calls == ["你好"]
    assert not store.recent(("wechat", "peer"), 1)


async def test_channel_marks_disconnect_and_recovers(channel, monkeypatch):
    ch, native, _ = channel
    original = native.ensure_process
    disconnected = asyncio.Event()
    recovered = asyncio.Event()
    ping_count = 0

    def ping():
        nonlocal ping_count
        ping_count += 1
        if ping_count == 2:
            raise NativeError("微信进程已退出")
        return original()

    real_sleep = asyncio.sleep

    async def short_sleep(delay):
        if delay == 8:
            assert not ch.ready and "已退出" in ch.last_error
            disconnected.set()
        await real_sleep(0.01)

    monkeypatch.setattr(native, "ensure_process", ping)
    monkeypatch.setattr("twin.channels.wechat.asyncio.sleep", short_sleep)
    ch.on_ready = lambda: recovered.set() if disconnected.is_set() else None
    task = asyncio.create_task(ch.run(FakeInbox()))
    try:
        await asyncio.wait_for(recovered.wait(), 2)
        assert ch.ready and ch.last_recovery > 0 and not ch.last_error
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_verified_public_feed_is_not_treated_as_new_private_chat(channel, monkeypatch):
    ch, native, _ = channel
    feed = "mcdonalds888"
    rows = native.session_list()
    rows.append(SessionRow(feed, 3, 100, 9, 49, feed, "推送"))
    monkeypatch.setattr(native, "session_list", lambda limit: rows)
    monkeypatch.setattr(native, "verified_accounts", lambda: {feed})
    inbox = FakeInbox()
    await ch._poll(inbox)
    assert not ch.allows(feed) and feed not in ch.cursors and feed not in ch.failures
    assert inbox.messages == []
