"""End-to-end: real SQLCipher 4 databases (built with the sqlcipher CLI) -> Twin store."""
import hashlib
import shutil
import subprocess

import pytest
import zstandard

from wxkit.db import WeChatDB
from wxkit.instance import Instance
from wxkit.keys import save_keys
from twin.memory.store import Store
from twin.memory.wechat_history import import_history

pytestmark = pytest.mark.skipif(shutil.which("sqlcipher") is None, reason="sqlcipher CLI missing")
OWNER = "wxid_me"
KEY = "ab" * 32


def make_db(path, salt_hex, sql):
    path.parent.mkdir(parents=True, exist_ok=True)
    script = f"PRAGMA key = \"x'{KEY}{salt_hex}'\";\n{sql}\n"
    out = subprocess.run(["sqlcipher", str(path)], input=script, capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return f"{KEY}{salt_hex}"


def hexblob(text, compress=False):
    raw = text.encode()
    if compress:
        raw = zstandard.ZstdCompressor().compress(raw)
    return "X'" + raw.hex() + "'"


@pytest.fixture
def storage(tmp_path, monkeypatch):
    root = tmp_path / "xwechat_files" / f"{OWNER}_ab12" / "db_storage"
    keys = {}
    salts = {"contact": "11" * 16, "session": "22" * 16, "message": "33" * 16}
    keys[salts["contact"]] = make_db(root / "contact/contact.db", salts["contact"],
        "CREATE TABLE contact(username TEXT, remark TEXT, nick_name TEXT, local_type INT, verify_flag INT);"
        "INSERT INTO contact VALUES('wxid_amy','Amy',NULL,1,0),('wxid_bob',NULL,'Bob',1,0),"
        "('9@chatroom',NULL,'爬山群',2,0),('gh_news',NULL,'公众号',1,24);")
    keys[salts["session"]] = make_db(root / "session/session.db", salts["session"],
        "CREATE TABLE SessionTable(username TEXT);"
        "INSERT INTO SessionTable VALUES('wxid_amy'),('9@chatroom'),('gh_news'),('filehelper');")
    amy, room = (f"Msg_{hashlib.md5(u.encode()).hexdigest()}" for u in ("wxid_amy", "9@chatroom"))
    quote = ('<?xml version="1.0"?><msg><appmsg><title>对 我说的</title><type>57</type>'
             f'<refermsg><type>1</type><fromusr>9@chatroom</fromusr><chatusr>{OWNER}</chatusr>'
             '<displayname>我</displayname><content>周六爬山</content></refermsg></appmsg></msg>')
    schema = ("CREATE TABLE Name2Id(user_name TEXT);"
              f"INSERT INTO Name2Id(rowid,user_name) VALUES(1,'{OWNER}'),(2,'wxid_amy'),(3,'wxid_bob');")
    for table in (amy, room):
        schema += (f"CREATE TABLE {table}(local_id INTEGER PRIMARY KEY, server_id INT, local_type INT,"
                   " sort_seq INT, real_sender_id INT, create_time INT, status INT, message_content TEXT);")
    schema += (
        f"INSERT INTO {amy} VALUES(1,0,1,1,2,1700000000,0,'周末有空吗');"
        f"INSERT INTO {amy} VALUES(2,0,1,2,1,1700000030,0,{hexblob('有 咋了', compress=True)});"
        f"INSERT INTO {amy} VALUES(3,0,3,3,2,1700000040,0,'<msg><img/></msg>');"
        f"INSERT INTO {amy} VALUES(4,0,1,4,1,1700000050,0,'1234');"
        f"INSERT INTO {room} VALUES(1,0,1,1,3,1700000100,0,'wxid_bob:\n周六爬山吗');"
        f"INSERT INTO {room} VALUES(2,0,{49 | 57 << 32},2,3,1700000200,0,{hexblob('wxid_bob:\n' + quote, True)});")
    keys[salts["message"]] = make_db(root / "message/message_0.db", salts["message"], schema)
    cache = tmp_path / "keys"
    save_keys(cache, {s: k for s, k in keys.items() if s != salts["message"]})
    return Instance("host", tmp_path / "xwechat_files", cache), keys, salts


def test_missing_message_key_is_explained(storage, tmp_path):
    data_root, _, _ = storage
    store = Store(tmp_path / "s.sqlite")
    with pytest.raises(RuntimeError, match="wechat-keys --watch"):
        import_history(store, WeChatDB(data_root), "我", progress=lambda *_: None)


def test_import_full_history(storage, tmp_path):
    data_root, keys, salts = storage
    save_keys(data_root.key_cache, keys)
    store = Store(tmp_path / "s.sqlite")
    counts = import_history(store, WeChatDB(data_root), "我", progress=lambda *_: None)
    assert counts == {"wxid_amy": 4, "9@chatroom": 2}          # gh_ and filehelper skipped
    amy = store.recent(("wechat", "wxid_amy"), 10)
    assert [m.text for m in amy] == ["周末有空吗", "有 咋了", "", "1234"]
    assert [m.outgoing for m in amy] == [False, True, False, True]
    assert amy[0].sender_name == "Amy" and amy[2].kind == "image" and amy[3].kind == "text"
    room = store.recent(("wechat", "9@chatroom"), 10)
    assert room[0].text == "周六爬山吗" and room[0].sender_id == "wxid_bob" and room[0].sender_name == "Bob"
    assert room[1].text == "对 我说的" and room[1].reply_to_me and room[1].quote == "我: 周六爬山"
    # Idempotent: same native local_id as the live channel.
    assert import_history(store, WeChatDB(data_root), "我", progress=lambda *_: None) == {}
