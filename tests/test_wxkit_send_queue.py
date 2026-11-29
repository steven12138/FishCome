import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from wxkit.instance import Instance
from wxkit.errors import StaleReply
from wxkit.native import DRAFT_BLOCKED, NativeError, NativeMessage, WeChatNative


def test_wechat_writers_queue_until_the_previous_receipt(tmp_path, monkeypatch):
    monkeypatch.setenv("WXKIT_HOME", str(tmp_path))
    first, second, third = (WeChatNative(Instance.sandbox("agent")) for _ in range(3))
    other = WeChatNative(Instance.sandbox("other"))
    picture = tmp_path / "hello.png"
    picture.touch()
    waiting_for_receipt = threading.Event()
    receipt_available = threading.Event()
    stages = []

    for client, label, msg_type in ((first, "first", 1), (second, "image", 3), (third, "last", 1)):
        client.storage = tmp_path / "wxid_owner_1234" / "db_storage"
        monkeypatch.setattr(client, "_focus", lambda: None)
        monkeypatch.setattr(client.instance, "restore_focus", lambda focus: None)
        monkeypatch.setattr(client, "ensure_process", lambda: (11, 22))
        monkeypatch.setattr(client, "ensure_open", lambda chat: SimpleNamespace(view=1, editor=2, button=3))
        monkeypatch.setattr(client, "session_record", lambda chat: None)

        def stage(pid, config, label=label):
            stages.append(("write", label, config["recipient"]))
            return ["NATIVE_CLICK_STARTED", "NATIVE_CLICK_RETURNED"]

        def receipt(chat, *, after, limit, label=label, msg_type=msg_type):
            if label == "first":
                waiting_for_receipt.set()
                assert receipt_available.wait(4)
            stages.append(("receipt", label, chat))
            return [NativeMessage(chat, len(stages), 1000, label, "wxid_owner", "me", msg_type=msg_type)]

        monkeypatch.setattr(client, "_send_in_background", stage)
        monkeypatch.setattr(client, "snapshot", receipt)

    def wait_for_queue_depth(size):
        queue = first._client_queue
        with queue._ready:
            # Enqueuing and waking are separate, so check wait depth while
            # releasing the condition between observations.
            deadline = time.monotonic() + 4
            while len(queue._waiting) != size and time.monotonic() < deadline:
                queue._ready.wait(timeout=0.01)
            assert len(queue._waiting) == size

    with ThreadPoolExecutor(max_workers=4) as pool:
        sending = pool.submit(first.send, "peer-a", "first")
        try:
            assert waiting_for_receipt.wait(4)
            queued_picture = pool.submit(second.send_image, "peer-b", picture)
            wait_for_queue_depth(1)
            queued_text = pool.submit(third.send, "peer-c", "last")
            wait_for_queue_depth(2)
            assert stages == [("write", "first", "peer-a")]

            def independent():
                with other._client_queue.turn():
                    return True

            assert pool.submit(independent).result(timeout=4)
        finally:
            receipt_available.set()
        assert all(f.result(timeout=4).confirmed for f in (sending, queued_picture, queued_text))
    assert stages == [("write", "first", "peer-a"), ("receipt", "first", "peer-a"),
                      ("write", "image", "peer-b"), ("receipt", "image", "peer-b"),
                      ("write", "last", "peer-c"), ("receipt", "last", "peer-c")]


def test_wechat_queue_excludes_another_process_and_can_be_nested(tmp_path, monkeypatch):
    monkeypatch.setenv("WXKIT_HOME", str(tmp_path))
    client = WeChatNative(Instance.sandbox("agent"))
    queue = client._client_queue
    argv = [sys.executable, "-c", """
import fcntl, sys
with open(sys.argv[1], 'a') as lock:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit(7)
""", str(queue.path)]
    with queue.turn(), queue.turn():
        assert subprocess.run(argv, check=False, timeout=4).returncode == 7
    assert subprocess.run(argv, check=False, timeout=4).returncode == 0


@pytest.mark.parametrize("persistent", [True, False])
def test_retry_editor_occupation_only_before_staging(monkeypatch, persistent):
    client = WeChatNative(Instance.sandbox("agent"))
    stages = []
    monkeypatch.setattr(client, "owner_active", lambda: False)
    monkeypatch.setattr("wxkit.native.time.sleep", lambda seconds: None)

    def gdb(pid, config):
        mode = config["mode"]
        stages.append(mode)
        if mode == "stage":
            return [DRAFT_BLOCKED] if persistent or len(stages) == 1 else ["NATIVE_DRAFT_VERIFIED"]
        if mode == "inspect":
            return ["NATIVE_STAGE_STATE text_matches=True send_enabled=True"]
        return ["NATIVE_CLICK_STARTED", "NATIVE_CLICK_RETURNED"]

    monkeypatch.setattr(client, "_run_gdb", gdb)
    result = client._send_in_background(10, {})
    if persistent:
        assert stages == ["stage", "stage", "stage"] and result == [DRAFT_BLOCKED]
    else:
        assert stages == ["stage", "stage", "inspect", "click"] and "NATIVE_CLICK_RETURNED" in result


def test_lost_click_report_never_clears_or_clicks_again(monkeypatch):
    client = WeChatNative(Instance.sandbox("agent"))
    stages = []
    monkeypatch.setattr(client, "owner_active", lambda: False)
    monkeypatch.setattr("wxkit.native.time.sleep", lambda seconds: None)

    def gdb(pid, config):
        mode = config["mode"]
        stages.append(mode)
        if mode == "stage":
            return ["NATIVE_DRAFT_VERIFIED"]
        if mode == "inspect":
            return ["NATIVE_STAGE_STATE text_matches=True send_enabled=True"]
        raise NativeError("lost click report")

    monkeypatch.setattr(client, "_run_gdb", gdb)
    with pytest.raises(NativeError, match="lost click report"):
        client._send_in_background(10, {})
    assert stages == ["stage", "inspect", "click"]


@pytest.mark.parametrize("when", ["before_stage", "before_click"])
def test_automated_reply_stops_for_new_incoming_without_clicking(monkeypatch, when):
    client = WeChatNative(Instance.sandbox("agent"))
    client.storage = client.instance.data_root / "wxid_me_1234" / "db_storage"
    monkeypatch.setattr("wxkit.native.time.sleep", lambda seconds: None)
    sent_before = NativeMessage("peer", 23, 1000, "上一句", "wxid_me", "我")
    new_message = NativeMessage("peer", 24, 1100, "等下，我改主意了", "peer", "朋友")
    stages = []

    def snapshot(chat, *, after, limit):
        assert chat == "peer" and after == 22
        return [sent_before, new_message] if when == "before_stage" or "inspect" in stages else [sent_before]

    def gdb(pid, config):
        mode = config["mode"]
        stages.append(mode)
        return {"stage": ["NATIVE_DRAFT_VERIFIED"],
                "inspect": ["NATIVE_STAGE_STATE text_matches=True send_enabled=True"],
                "clear": ["NATIVE_DRAFT_CLEARED"]}[mode]

    monkeypatch.setattr(client, "snapshot", snapshot)
    monkeypatch.setattr(client, "_run_gdb", gdb)
    with pytest.raises(StaleReply):
        client._send_in_background(10, {"seen_id": 22, "recipient": "peer"})
    assert stages == ([] if when == "before_stage" else ["stage", "inspect", "clear"])
