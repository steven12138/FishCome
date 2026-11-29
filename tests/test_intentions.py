"""Intentions are one persistent Todo/Commitment store: scoped, triggered, recoverable, private."""

import json
import time

import pytest

from twin.events import Message
from twin.memory.store import Store
from twin.stream import Stream


def store_at(tmp_path, name="intentions.sqlite"):
    return Store(tmp_path / name)


def test_intention_survives_restart_and_is_scoped_to_its_target(tmp_path):
    store = store_at(tmp_path)
    source, target = ("wechat", "alice"), ("wechat", "bob")
    iid = Stream(store).intend(
        "我打算对 Alice 喵一下", source_key=source, source_person="alice", source_name="Alice",
        target_key=target, target_person="bob", kind="one_shot", trigger="session")

    again = Stream(store)          # a new process on the same DB
    assert [r["id"] for r in again.relevant(time.time(), key=target, person="bob", event="session")] == [iid]
    assert again.relevant(time.time(), key=source, person="alice", event="session") == []
    assert again.relevant(time.time(), key=("wechat", "bob"), person="bob", event="session") == []
    row = again.get(iid)
    assert row["source_chat"] == "alice" and row["target_chat"] == "bob"
    assert row["status"] == "pending"
    assert again.threads()


def test_delayed_time_intention_claims_once_and_retries_after_cooldown(tmp_path):
    store = store_at(tmp_path)
    stream = Stream(store)
    now = time.time()
    iid = stream.intend("我打算查一下资料", target_key=("wechat", "bob"),
                        kind="one_shot", trigger="time", due_ts=now + 60)
    assert stream.due(now) == []
    assert stream.next_due(now) == pytest.approx(now + 60, abs=1)
    assert [r["id"] for r in stream.due(now + 61)] == [iid]

    assert stream.claim(iid) is not None
    assert stream.get(iid)["status"] == "active"
    assert stream.due(now + 62) == []                 # repeat-execution guard
    assert [r["id"] for r in stream.due(now + 700)] == [iid]   # retry after the cooldown

    assert stream.complete(iid, "done")
    assert stream.due(now + 2000) == []               # a completed one-shot stops firing
    assert stream.relevant(now + 2000, key=("wechat", "bob"), person="bob") == []


def test_postpone_and_cancel_change_the_schedule(tmp_path):
    store = store_at(tmp_path)
    stream = Stream(store)
    now = time.time()
    iid = stream.intend("我打算回答 Alice", target_key=("wechat", "bob"),
                        kind="one_shot", trigger="time", due_ts=now)
    assert stream.postpone(iid, 120) == pytest.approx(now + 120, abs=1)
    assert stream.due(now + 60) == []
    assert [r["id"] for r in stream.due(now + 130)] == [iid]
    assert stream.cancel(iid, "不需要了")
    assert stream.due(now + 200) == []
    assert stream.get(iid)["status"] == "cancelled"


def test_long_term_rule_does_not_leak_between_chats(tmp_path):
    store = store_at(tmp_path)
    stream = Stream(store)
    alice, bob = ("wechat", "alice"), ("wechat", "bob")
    iid = stream.intend("跟 Alice 说话每句末尾加喵", target_key=alice,
                        kind="long_term", trigger="session")
    assert [r["id"] for r in stream.relevant(time.time(), key=alice, person="alice")] == [iid]
    assert stream.relevant(time.time(), key=bob, person="bob") == []

    # A long-term rule with no explicit target stays in the chat where it was made.
    other = stream.intend("对 Bob 用您", source_key=bob, kind="long_term", trigger="session")
    assert [r["id"] for r in stream.relevant(time.time(), key=bob, person="bob")] == [other]
    assert [r["id"] for r in stream.relevant(time.time(), key=alice, person="alice")] == [iid]


def test_structured_condition_retrieval(tmp_path):
    store = store_at(tmp_path)
    stream = Stream(store)
    target = ("wechat", "bob")
    iid = stream.intend(
        "我打算回答 Alice 的 Hecke 问题", target_key=target, kind="conditional", trigger="event",
        condition=json.dumps({"person": "bob", "contains": "Hecke"}, ensure_ascii=False))
    hit = Message("wechat", "bob", "1", "bob", "Alice", "这个 Hecke 作用怎么理解")
    miss = Message("wechat", "bob", "2", "bob", "Alice", "今天天气不错")
    assert [r["id"] for r in stream.relevant(time.time(), key=target, person="bob", recent=[hit])] == [iid]
    assert stream.relevant(time.time(), key=target, person="bob", recent=[miss]) == []


def test_old_todo_rows_migrate_into_intentions(tmp_path):
    store = store_at(tmp_path, "old.sqlite")
    store.db.executescript("""
        CREATE TABLE stream_threads (id INTEGER PRIMARY KEY, ts REAL, title TEXT, text TEXT, done_ts REAL);
    """)
    store.db.execute("INSERT INTO stream_threads (ts, title, text, done_ts) VALUES (?, 'Alice', '答应问乌龟', NULL)",
                     (time.time(),))
    store.db.commit()
    stream = Stream(store)
    rows = stream.threads()
    assert rows and rows[0]["text"] == "答应问乌龟" and rows[0]["status"] == "pending"
    assert stream.get(1)["kind"] == "one_shot"


def test_promise_resolve_remains_the_todo_surface(tmp_path):
    stream = Stream(store_at(tmp_path))
    iid = stream.promise("Alice", "答应问乌龟", source_key=("wechat", "alice"))
    assert [r["id"] for r in stream.threads()] == [iid]
    assert stream.resolve(iid, "问过了")
    assert stream.threads() == []
