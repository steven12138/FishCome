"""wxkit without a real client: instance binding, login states, the Bot API and the HTTP API."""

import asyncio
import time

import pytest

import wxkit.instance as inst
from wxkit import Bot, FileBox, MessageType, ScanStatus
from wxkit.instance import Instance
from wxkit.native import NativeMessage, Receipt, SessionRow
from wxkit.qr import LoginWatcher


# -- instance binding -------------------------------------------------------------

def test_host_and_sandbox_never_pick_each_others_process(monkeypatch):
    monkeypatch.setattr(inst, "wechat_processes", lambda: {100: None, 200: "agent", 300: "other"})
    monkeypatch.setattr(inst, "niri_windows", lambda: [])
    assert Instance.host().pids() == [100]
    assert Instance.sandbox("agent").pids() == [200]
    assert Instance.sandbox("nobody").pids() == []
    assert Instance.parse("sandbox:agent").name == "agent"
    assert Instance.parse(None).is_host
    with pytest.raises(ValueError):
        Instance.parse("sandbox:../x")


def test_storage_comes_from_open_files_inside_own_root_only(tmp_path, monkeypatch):
    mine = tmp_path / "box/xwechat_files/wxid_bot_ab12/db_storage"
    theirs = tmp_path / "host/xwechat_files/wxid_owner_cd34/db_storage"
    theirs.mkdir(parents=True)
    box = Instance("agent", tmp_path / "box/xwechat_files", tmp_path / "keys")
    monkeypatch.setattr(Instance, "pid", lambda self: 1)
    monkeypatch.setattr(inst, "open_storage", lambda pid: theirs)
    with pytest.raises(inst.NativeError):          # another client's account is never used
        box.storage()
    (mine / "session").mkdir(parents=True)
    (mine / "session/session.db").write_bytes(b"x")
    assert box.storage() == mine and not box.logged_in()
    monkeypatch.setattr(inst, "open_storage", lambda pid: mine)
    assert box.storage() == mine and box.logged_in()
    assert Instance.owner_of(mine) == "wxid_bot"


def test_sandbox_focus_never_pauses_but_host_does(monkeypatch):
    from wxkit.native import WeChatNative
    monkeypatch.setattr(inst, "focused_window", lambda: (5, "wechat", 200))
    monkeypatch.setattr(inst, "instance_of", lambda pid: "agent" if pid == 200 else None)
    box = WeChatNative(Instance.sandbox("agent"))
    host = WeChatNative(Instance.host())
    assert box.instance.focused() and not box.owner_active()       # agent owns its client
    assert not host.owner_active()                                  # the focused window is the sandbox's
    monkeypatch.setattr(inst, "focused_window", lambda: (6, "wechat", 100))
    assert host.owner_active()


def test_login_watcher_follows_refreshes(monkeypatch):
    urls = [["http://weixin.qq.com/x/AAA"], ["http://weixin.qq.com/x/AAA", "http://weixin.qq.com/x/BBB"], []]
    logged = [False, False, False, True]
    monkeypatch.setattr("wxkit.qr.memory_urls", lambda pid: urls.pop(0))
    box = Instance.sandbox("agent")
    monkeypatch.setattr(Instance, "pid", lambda self: 1)
    monkeypatch.setattr(Instance, "logged_in", lambda self: logged.pop(0))
    watcher = LoginWatcher(box)
    state, changed = watcher.poll()
    assert (state.status, state.url, changed) == (ScanStatus.Waiting, "http://weixin.qq.com/x/AAA", True)
    time.sleep(0.01)
    state, _ = watcher.poll()
    assert state.url.endswith("BBB")                     # the newer payload wins over the stale one
    assert watcher.poll()[0].status == ScanStatus.Scanned
    assert watcher.poll()[0].status == ScanStatus.Confirmed


# -- Bot API -------------------------------------------------------------------------------

class FakeNative:
    owner = "wxid_bot"

    def __init__(self):
        self.rows = {"wxid_amy": [NativeMessage("wxid_amy", 1, 1_700_000_000_000, "早", "wxid_amy", "wxid_bot")],
                     "9@chatroom": []}
        self.sent = []
        self.storage = None

    def ensure_process(self):
        return 1, 0

    def owner_active(self):
        return False

    def verified_accounts(self):
        return {"gh_news"}

    def contacts(self):
        return {"wxid_amy": {"remark": "Amy", "nick": "amy_nick"}, "9@chatroom": {"remark": "", "nick": "爬山群"},
                "gh_news": {"remark": "", "nick": "新闻"}}

    def display_name(self, user):
        info = self.contacts().get(user, {})
        return info.get("remark") or info.get("nick") or user

    def resolve(self, names):
        lookup = {"Amy": "wxid_amy", "爬山群": "9@chatroom"}
        return [lookup.get(n, n) for n in names]

    def session_list(self, limit=300):
        return [SessionRow(chat, 0, 0, max((r.local_id for r in rows), default=0), 1, "", "")
                for chat, rows in self.rows.items()]

    def read_new(self, chat, after, limit=100):
        return [r for r in self.rows[chat] if r.local_id > after][:limit]

    def history(self, chat, limit):
        return self.rows[chat][-limit:]

    def send(self, chat, text):
        self.sent.append((chat, text))
        local_id = 100 + len(self.sent)
        self.rows[chat].append(NativeMessage(chat, local_id, int(time.time() * 1000), text, self.owner, chat))
        return Receipt(local_id, time.time(), True, True)

    def close(self):
        pass


@pytest.fixture
def bot(tmp_path):
    bot = Bot(Instance("agent", tmp_path / "x", tmp_path / "keys"), state_dir=tmp_path / "state",
              native=FakeNative(), replay_unread=False)
    bot._account, bot._logged_in = "wxid_bot", True
    bot._verified = {"gh_news"}
    bot._baseline()
    return bot


async def test_events_registry_and_replies(bot):
    seen, events = [], []
    bot.on("message", lambda msg: seen.append(msg))

    @bot.msg_register(MessageType.Text)                     # itchat default: private chats
    def private(msg):
        return f"收到 {msg.text()}"

    @bot.msg_register("Text", is_group_chat=True)
    async def group(msg):
        events.append(("group", msg.mention_self()))
        return None

    bot.native.rows["wxid_amy"].append(NativeMessage("wxid_amy", 2, 1_700_000_001_000, "在吗", "wxid_amy", "wxid_bot"))
    room_msg = NativeMessage("9@chatroom", 1, 1_700_000_002_000, "@bot 爬山", "wxid_cat", "9@chatroom",
                             is_group=True, mentions_me=True)
    bot.native.rows["9@chatroom"].append(room_msg)
    await bot._poll()
    assert [m.text() for m in seen][:2] == ["在吗", "@bot 爬山"]
    first = seen[0]
    assert first.talker().alias() == "Amy" and first.talker().name() == "amy_nick" and first.room() is None
    assert seen[1].room().topic() == "爬山群" and seen[1].mention_self()
    assert bot.native.sent == [("wxid_amy", "收到 在吗")]
    assert events == [("group", True)]
    # The bot's own reply shows up as a self message and is not answered again.
    seen.clear()
    await bot._poll()
    assert seen and seen[0].self() and bot.native.sent == [("wxid_amy", "收到 在吗")]


async def test_finders_say_and_itchat_aliases(bot):
    amy = await bot.Contact.find("Amy")
    assert amy.id == "wxid_amy"
    assert await bot.Room.find("Amy") is None
    room = await bot.Room.find(topic="爬山群")
    assert room.id == "9@chatroom"
    assert [c.id for c in await bot.get_mps()] == ["gh_news"]
    assert [c.id for c in await bot.search_friends(remark_name="Amy")] == ["wxid_amy"]
    sent = await room.say("出发", amy)
    assert bot.native.sent[-1] == ("9@chatroom", "@Amy 出发") and sent.self()
    long = "很长的一句话。" * 40
    await amy.say(long)
    pieces = [text for chat, text in bot.native.sent if chat == "wxid_amy"]
    assert "".join(pieces) == long and all(len(p) <= 150 for p in pieces)


def test_filebox_roundtrip(tmp_path):
    box = FileBox.from_bytes(b"\x89PNG....", "a.png")
    assert box.mimetype == "image/png"
    out = box.to_file(tmp_path)
    assert out.read_bytes() == b"\x89PNG...." and FileBox.from_file(out).to_bytes() == b"\x89PNG...."
    with pytest.raises(FileExistsError):
        box.to_file(out)


async def test_http_api(bot):
    from fastapi.testclient import TestClient

    from wxkit.server import create_app
    bot.start = bot.stop = lambda *a: asyncio.sleep(0)       # no background loop in the test
    app = create_app(bot.instance, token="t", bot=bot)
    with TestClient(app) as client:
        assert client.get("/status").status_code == 401
        auth = {"Authorization": "Bearer t"}
        status = client.get("/status", headers=auth).json()
        assert status["logged_in"] and status["user"]["id"] == "wxid_bot"
        assert {c["id"] for c in client.get("/contacts", headers=auth).json()} >= {"wxid_amy"}
        assert client.get("/rooms", headers=auth).json() == [{"id": "9@chatroom", "topic": "爬山群"}]
        result = client.post("/send", headers=auth, json={"to": "Amy", "text": "hi"}).json()
        assert result["ok"] and bot.native.sent[-1] == ("wxid_amy", "hi")
        messages = client.get("/chats/wxid_amy/messages", headers=auth).json()
        assert messages[-1]["text"] == "hi" and messages[-1]["self"]
        assert client.get("/", headers=auth).status_code == 200


# -- keys: the login trap's verification ------------------------------------------

def _sqlcipher_db(path, key_hex):
    import shutil
    import subprocess
    if not shutil.which("sqlcipher"):
        pytest.skip("sqlcipher CLI not installed")
    script = f"PRAGMA key = \"x'{key_hex}'\";\nCREATE TABLE t(a);\nINSERT INTO t VALUES (1);\n"
    subprocess.run(["sqlcipher", str(path)], input=script, text=True, check=True, capture_output=True)
    return path.read_bytes()[:4096]


def test_verify_page_and_passphrase_forms(tmp_path):
    import hashlib
    from wxkit.keys import PASS_MASK, key_from_pass, verify_page
    key = hashlib.sha256(b"test key").digest()
    page = _sqlcipher_db(tmp_path / "a.db", key.hex())
    assert verify_page(key, page)
    assert not verify_page(bytes(32), page)
    mask = lambda data: bytes(b ^ PASS_MASK[i & 31] for i, b in enumerate(data))
    # masked raw 32-byte key (what SQLCipher keeps in its cipher context)
    assert key_from_pass(mask(key), page) == ("plain-raw", key)
    # masked x'<key><salt>' keyspec
    spec = f"x'{key.hex()}{page[:16].hex()}'".encode()
    assert key_from_pass(mask(spec), page) == ("plain-hex", key)
    # unrelated bytes never verify
    assert key_from_pass(mask(b"\x01" * 32), page) is None


def test_store_key_matches_database_by_salt(tmp_path):
    from wxkit.keys import load_keys, store_key
    box = Instance("agent", tmp_path, tmp_path / "keys")
    store_key(box, bytes(range(16)), bytes(32))
    assert load_keys(tmp_path / "keys") == {bytes(range(16)).hex(): "00" * 32 + bytes(range(16)).hex()}


# -- Bot conveniences -----------------------------------------------------------------

async def test_find_accepts_a_unique_substring(bot):
    bot.native.contacts = lambda: {"wxid_he": {"remark": "", "nick": "老师好我是何同学"},
                                   "wxid_a": {"remark": "同学A", "nick": ""},
                                   "wxid_b": {"remark": "同学B", "nick": ""}}

    def strict(names):
        raise inst.NativeError("no exact match")
    bot.native.resolve = strict
    assert (await bot.find("何同学")).id == "wxid_he"
    assert await bot.find("同学") is None                       # ambiguous: never guess
    assert sorted(await bot.find_like("同学")) == ["wxid_a", "wxid_b", "wxid_he"]


def test_owner_is_known_before_run(tmp_path, monkeypatch):
    storage = tmp_path / "xwechat_files/wxid_tong_e6d5/db_storage"
    storage.mkdir(parents=True)
    box = Instance("agent", tmp_path / "xwechat_files", tmp_path / "keys")
    monkeypatch.setattr(Instance, "logged_in", lambda self: True)
    native = FakeNative()
    native.storage = storage
    fresh = Bot(box, state_dir=tmp_path / "state", native=native)
    assert fresh.owner == "wxid_tong"
    raw = NativeMessage("wxid_he", 1, 0, "hi", "wxid_tong", "wxid_he")
    from wxkit.client import Message
    assert Message(fresh, raw).self()


def test_later_databases_are_derived_from_the_kept_passphrase(tmp_path):
    import shutil
    import subprocess
    from wxkit.keys import derive_key, key_from_pass, PASS_MASK, save_passphrase, load_keys, verify_page
    if not shutil.which("sqlcipher"):
        pytest.skip("sqlcipher CLI not installed")
    first, later = tmp_path / "message_0.db", tmp_path / "message_1.db"
    # Build both with a *passphrase* (PBKDF2), like WeChat's first open of a database.
    for db in (first, later):
        subprocess.run(["sqlcipher", str(db)], text=True, check=True, capture_output=True,
                       input="PRAGMA key = 'wechat account passphrase';\nCREATE TABLE t(a);\n")
    secret = b"wechat account passphrase"
    masked = bytes(b ^ PASS_MASK[i & 31] for i, b in enumerate(secret))
    found = key_from_pass(masked, first.read_bytes()[:4096])
    assert found and found[0] == "plain-pbkdf2-256000" and found[2] == secret
    cache = tmp_path / "keys"
    save_passphrase(cache, found[2])
    assert (tmp_path / "keys.pass").stat().st_mode & 0o777 == 0o600
    spec = derive_key(later, cache)                     # never seen at login
    assert spec and verify_page(bytes.fromhex(spec[:64]), later.read_bytes()[:4096])
    assert load_keys(cache)[later.read_bytes()[:16].hex()] == spec
