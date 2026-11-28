import asyncio
import base64
import hashlib
import io
import struct
from pathlib import Path

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from PIL import Image

from wxkit import media
from wxkit.parse import NativeMessage, parse_content
from twin.config import WeChatConfig
from twin.events import Message

OWNER = "wxid_owner"
CODE = 1812182439          # & 0xFF == 0xA7


def jpeg(color="red", size=(64, 48)) -> bytes:
    """A noisy JPEG, so that it is larger than the 1 KiB AES part like real photos."""
    import random
    rng = random.Random(f"{color}{size}")
    image = Image.frombytes("RGB", size, bytes(rng.randrange(256) for _ in range(size[0] * size[1] * 3)))
    out = io.BytesIO()
    image.save(out, "JPEG", quality=95)
    return out.getvalue()


def v2(plain: bytes, key: media.ImageKey, aes_len=1024, xor_len=None) -> bytes:
    """Build a WeChat 4.x V2 image container the way the client writes it."""
    xor_len = len(plain) - aes_len if xor_len is None else xor_len
    padder = padding.PKCS7(128).padder()
    head = padder.update(plain[:aes_len]) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key.aes), modes.ECB()).encryptor()
    head = encryptor.update(head) + encryptor.finalize()
    middle = plain[aes_len:len(plain) - xor_len]
    tail = bytes(b ^ key.xor for b in plain[len(plain) - xor_len:])
    return media.V2_MAGIC + struct.pack("<II", aes_len, xor_len) + b"\x01" + head + middle + tail


def account(tmp_path: Path) -> Path:
    """xwechat_files/<wxid>/db_storage plus the sibling home/.xwechat kvcomm folder."""
    storage = tmp_path / "WeChat_Data/xwechat_files/wxid_owner_15bb/db_storage"
    storage.mkdir(parents=True)
    kv = tmp_path / "WeChat_Data/home/.xwechat/net/kvcomm"
    kv.mkdir(parents=True)
    (kv / f"key_{CODE}_4067695901_1_1795828846_1450238933_3600_input.statistic").write_text("")
    (kv / "key_reportnow_999_1.monitor").write_text("")
    return storage


def the_key():
    return media.ImageKey(hashlib.md5(f"{CODE}{OWNER}".encode()).hexdigest()[:16].encode(), CODE & 0xFF)


def test_v2_roundtrip_and_key_derivation(tmp_path):
    storage = account(tmp_path)
    key = the_key()
    assert key.xor == 0xA7
    plain = jpeg()
    img = storage.parent / "msg/attach" / hashlib.md5(b"wxid_peer").hexdigest() / "2026-11/Img"
    img.mkdir(parents=True)
    (img / ("a" * 32 + "_t.dat")).write_bytes(v2(plain, key))
    assert media.decrypt_dat(v2(plain, key), key) == plain
    # with a plain middle part, and a block-aligned AES part (PKCS#7 adds a whole block)
    big = jpeg(size=(400, 300))
    assert media.decrypt_dat(v2(big, key, aes_len=1024, xor_len=100), key) == big
    found = media.find_image_key(storage, OWNER)
    assert found == key


def test_media_store_prefers_full_image_over_thumbnail(tmp_path):
    storage = account(tmp_path)
    key = the_key()
    md5 = "b" * 32
    ts = 1795829831000
    import time
    month = time.strftime("%Y-%m", time.localtime(ts / 1000))
    img = storage.parent / "msg/attach" / hashlib.md5(b"wxid_peer").hexdigest() / month / "Img"
    img.mkdir(parents=True)
    (img / f"{md5}_t.dat").write_bytes(v2(jpeg("blue", (32, 24)), key))
    (img / f"{md5}.dat").write_bytes(v2(jpeg("green", (640, 480)), key))
    store = media.MediaStore(storage, OWNER, tmp_path / "cache")
    path, quality = store.image("wxid_peer", md5, ts)
    assert quality == "normal" and Image.open(path).size == (640, 480)


def test_sticker_download_is_checked_against_md5(tmp_path):
    raw = jpeg("yellow")
    md5 = hashlib.md5(raw).hexdigest()
    xml = (f'<msg><emoji fromusername = "wxid_peer" type="2" md5="{md5}" len = "{len(raw)}" '
           f'cdnurl = "http://example.invalid/stodownload?m={md5}&amp;filekey=1" aeskey= "" '
           f'width= "240" height= "240" desc= "" ></emoji></msg>')
    info = media.parse_sticker(xml)
    assert info.md5 == md5 and info.cdnurl.endswith("filekey=1") and info.width == 240
    calls = []
    store = media.MediaStore(Path("/nonexistent"), OWNER, tmp_path / "cache",
                             fetch=lambda url: calls.append(url) or raw)
    assert store.sticker(info).exists()
    assert store.sticker(info).exists() and len(calls) == 1      # cached by md5
    bad = media.MediaStore(Path("/nonexistent"), OWNER, tmp_path / "other", fetch=lambda url: b"junk")
    assert bad.sticker(info) is None
    offline = media.MediaStore(Path("/nonexistent"), OWNER, tmp_path / "offline",
                               fetch=lambda url: (_ for _ in ()).throw(AssertionError("no download")))
    assert offline.sticker(info, download=False) is None


def test_sticker_caption_from_desc():
    # language/text records: field 1 { 1: "zh_cn", 2: "捂脸" }
    inner = b"\x0a\x05zh_cn\x12" + bytes([len("捂脸".encode())]) + "捂脸".encode()
    raw = base64.b64encode(b"\x0a" + bytes([len(inner)]) + inner).decode()
    assert media.sticker_desc(raw) == "捂脸"
    assert media.sticker_desc("") == ""


def test_animated_sticker_becomes_frame_strip():
    frames = [Image.new("RGB", (100, 100), c) for c in ("red", "green", "blue", "white", "black")]
    out = io.BytesIO()
    frames[0].save(out, "GIF", save_all=True, append_images=frames[1:], duration=100)
    strip = Image.open(io.BytesIO(media.to_viewable(out.getvalue())))
    assert strip.width > strip.height * 3


def test_wxgf_alpha_plane_does_not_replace_color_and_repairs_old_cache(tmp_path, monkeypatch):
    storage = account(tmp_path)
    image_folder = storage.parent / "msg/attach" / hashlib.md5(b"wxid_peer").hexdigest() / "2026-11/Img"
    image_folder.mkdir(parents=True)
    md5 = "a" * 32
    alpha, color = (b"\x00\x00\x00\x01" + body for body in (b"mask", b"picture"))
    raw = b"wxgf\x12" + bytes(13) + b"info" + struct.pack(">I", len(alpha)) + alpha
    raw += struct.pack(">I", len(color)) + color
    (image_folder / f"{md5}.dat").write_bytes(v2(raw, the_key(), aes_len=16))
    cache = tmp_path / "cache"
    cache.mkdir()
    Image.new("RGB", (48, 48), "white").save(cache / f"{md5}.jpg")

    def decode(stream):
        image = Image.new("L", (48, 48), 255) if stream == alpha else Image.new("RGB", (48, 48), "red")
        if stream == alpha:
            image.paste(0, (0, 0, 24, 48))
        else:
            assert stream == color
        output = io.BytesIO()
        image.save(output, "PNG")
        return output.getvalue()

    monkeypatch.setattr(media.shutil, "which", lambda _: "/ffmpeg")
    monkeypatch.setattr(media, "_hevc_still", decode)
    store = media.MediaStore(storage, OWNER, cache)
    path, quality = store.image("wxid_peer", md5, 0)
    assert quality == "normal" and path.name == f"{md5}_w.jpg"
    with Image.open(path) as preview:
        assert preview.getpixel((8, 8)) == (255, 255, 255)
        assert preview.getpixel((40, 8))[1] == 0
    assert store.image("wxid_peer", md5, 0) == (path, quality)


RECORD = '''wxid_peer:\n<?xml version="1.0"?>
<msg><appmsg><title>Chat History for 桐. and 黄尚禹</title><des>桐.: 喵\n黄尚禹: 还真是</des>
<type>19</type><recorditem><![CDATA[<recordinfo><title>Chat History</title><datalist count="3">
<dataitem datatype="1" dataid="1"><datadesc>喵 于是乎什么也没有</datadesc><sourcename>桐.</sourcename></dataitem>
<dataitem datatype="2" dataid="2"><sourcename>黄尚禹</sourcename></dataitem>
<dataitem datatype="1" dataid="3"><datadesc>还真是&#x0A;草</datadesc><sourcename>黄尚禹</sourcename></dataitem>
</datalist></recordinfo>]]></recorditem></appmsg></msg>'''


def test_forwarded_chat_history_lists_each_line():
    got = parse_content(RECORD, "wxid_peer")
    assert got["kind"] == "record"
    assert got["text"].splitlines() == ["[聊天记录] Chat History for 桐. and 黄尚禹", "桐.: 喵 于是乎什么也没有",
                                        "黄尚禹: [图片]", "黄尚禹: 还真是 草"]


def test_other_message_types():
    pat = '<msg><appmsg appid="" sdkver="0"><title>A tickled B 的头</title><type>62</type></appmsg></msg>'
    assert parse_content(pat) == {"text": "A tickled B 的头", "kind": "pat"}
    file = '<?xml version="1.0"?><msg><appmsg><title>output.pdf</title><type>6</type></appmsg></msg>'
    assert parse_content(file) == {"text": "[文件] output.pdf", "kind": "file"}
    link = ('<msg><appmsg><title>ICPC 过题反应</title><des>UP主：小叶子</des><type>4</type></appmsg></msg>')
    assert parse_content(link)["text"] == "[链接] ICPC 过题反应 — UP主：小叶子"
    revoke = '<?xml version="1.0"?><sysmsg type="revokemsg"><revokemsg><content>"x" recalled a message</content></revokemsg></sysmsg>'
    assert parse_content(revoke) == {"text": '"x" recalled a message', "kind": "system"}
    money = '<msg><appmsg><title>微信转账</title><des>收到转账0.01元</des><type>2000</type></appmsg></msg>'
    assert parse_content(money) == {"text": "[转账] 收到转账0.01元", "kind": "transfer"}
    sticker = '<msg><emoji md5="' + "c" * 32 + '" cdnurl="http://x"></emoji></msg>'
    assert parse_content(sticker)["kind"] == "sticker"


def test_quoted_media_keeps_its_uuid():
    content = '&lt;msg&gt;&lt;img md5="x"/&gt;&lt;/msg&gt;'
    xml = ('wxid_peer:\n<?xml version="1.0"?><msg><appmsg><title>这个图</title><type>57</type><refermsg>'
           f'<type>3</type><fromusr>wxid_me</fromusr><chatusr>wxid_peer</chatusr><displayname>桐.</displayname>'
           f'<content>{content}</content><msgsource>&lt;msgsource&gt;&lt;sec_msg_node&gt;&lt;uuid&gt;ff95_&lt;/uuid&gt;'
           '&lt;/sec_msg_node&gt;&lt;/msgsource&gt;</msgsource></refermsg></appmsg></msg>')
    got = parse_content(xml, "wxid_peer")
    assert got["quote"] == "桐.: [图片]" and got["quote_uuid"] == "ff95"


def test_render_reads_like_the_chat():
    def m(kind, text):
        return Message("wechat", "c", "1", "s", "n", text, kind=kind)
    assert m("image", "一只猫").render() == "[图片：一只猫]"
    assert m("sticker", "").render() == "[表情]"
    assert m("voice", "你好").render() == "[语音] 你好"
    assert m("file", "[文件] a.pdf").render() == "[文件] a.pdf"
    assert len(m("record", "[聊天记录] t\n" + "a: b\n" * 300).render()) > 1000


class FakeVision:
    def __init__(self):
        self.seen, self.store = [], {}

    def _load(self):
        return self.store

    def put(self, key, text):
        self.store[key] = text

    async def describe(self, path, kind="image", context=""):
        self.seen.append((Path(path).name, kind))
        text = {"image": "门上贴着感恩节通知", "sticker": "小猫懵圈"}[kind]
        self.store[f"{kind}:{Path(path).name}"] = text
        return text


class FakeMedia:
    def __init__(self, tmp):
        self.tmp = tmp

    def image(self, chat, md5, ts, wait=0):
        path = self.tmp / f"{md5}.jpg"
        path.write_bytes(jpeg())
        return path, "normal"

    def sticker(self, info, download=True):
        path = self.tmp / f"{info.md5}.jpg"
        path.write_bytes(jpeg())
        return path

    def video(self, md5, ts):
        return None


def test_channel_describes_live_media_and_fills_quotes(tmp_path):
    from twin.channels.wechat import WeChat
    channel = WeChat.__new__(WeChat)
    channel.media, channel.vision, channel.media_text, channel.by_svrid = FakeMedia(tmp_path), FakeVision(), {}, {}
    channel.config = WeChatConfig(sticker_download=True)
    sticker = '<msg><emoji md5="' + "d" * 32 + '" cdnurl="http://x" desc=""></emoji></msg>'
    rows = [
        NativeMessage("wxid_peer", 171, 1, "", "wxid_peer", OWNER, kind="image", msg_type=3,
                      media_md5="a" * 32, uuid="ff95"),
        NativeMessage("wxid_peer", 172, 2, "", "wxid_peer", OWNER, kind="sticker", msg_type=47, sticker=sticker),
        NativeMessage("wxid_peer", 174, 3, "这个图", "wxid_peer", OWNER, quote="桐.: [图片]", quote_uuid="ff95"),
    ]
    asyncio.run(channel._enrich(rows))
    assert rows[0].text == "门上贴着感恩节通知" and rows[0].media.endswith(".jpg")
    assert rows[1].text == "小猫懵圈"
    assert rows[2].quote == "桐.: [图片：门上贴着感恩节通知]"
    assert channel.vision.store["uuid:ff95"] == "门上贴着感恩节通知"
    # history replays only use what was described before: no new model calls
    again = [NativeMessage("wxid_peer", 171, 1, "", "wxid_peer", OWNER, kind="image", msg_type=3,
                           media_md5="a" * 32, uuid="ff95")]
    calls = len(channel.vision.seen)
    asyncio.run(channel._enrich(again, live=False))
    assert again[0].text == "门上贴着感恩节通知" and len(channel.vision.seen) == calls


def test_quotes_resolve_by_server_id(tmp_path):
    """A quoted voice message shows its transcript; a quoted forward shows its lines."""
    from twin.channels.wechat import WeChat
    channel = WeChat.__new__(WeChat)
    channel.media, channel.vision, channel.media_text, channel.by_svrid = FakeMedia(tmp_path), FakeVision(), {}, {}
    channel.config = WeChatConfig(sticker_download=True)
    rows = [
        NativeMessage("wxid_peer", 100, 1, "明天感恩节怎么过", "wxid_peer", OWNER, kind="voice", msg_type=34, svrid=11),
        NativeMessage("wxid_peer", 101, 2, "[聊天记录] t\na: 喵", "wxid_peer", OWNER, kind="record", msg_type=49,
                      svrid=12),
        NativeMessage("wxid_peer", 102, 3, "你说啥", OWNER, "wxid_peer", quote="Remembrance: [语音]", quote_svrid=11),
        NativeMessage("wxid_peer", 103, 4, "笑死", OWNER, "wxid_peer", quote="桐.: [聊天记录] t", quote_svrid=12),
        NativeMessage("wxid_peer", 104, 5, "嗯", OWNER, "wxid_peer", quote="桐.: 原话", quote_svrid=99),
    ]
    asyncio.run(channel._enrich(rows))
    assert rows[2].quote == "Remembrance: [语音] 明天感恩节怎么过"
    assert rows[3].quote.startswith("桐.: [聊天记录] t") and "a: 喵" in rows[3].quote
    assert rows[4].quote == "桐.: 原话"          # unknown original: keep what the quote carries


def test_quote_parse_keeps_server_id():
    xml = ('<msg><appmsg><title>你说啥</title><type>57</type><refermsg><type>34</type><svrid>1552491790962795287</svrid>'
           '<fromusr>wxid_peer</fromusr><displayname>R</displayname><content>x</content></refermsg></appmsg></msg>')
    got = parse_content(xml, "wxid_peer")
    assert got["quote"] == "R: [语音]" and got["quote_svrid"] == 1552491790962795287


def test_picture_downloaded_later_is_read_and_stored(tmp_path):
    """The client finishes the download after the message arrived: read it then, update the stored row."""
    from twin.channels.wechat import WeChat
    from twin.memory.store import Store

    class LateMedia(FakeMedia):
        def __init__(self, tmp):
            super().__init__(tmp)
            self.ready = False

        def image(self, chat, md5, ts, wait=0):
            return super().image(chat, md5, ts) if self.ready else (None, "")

    store = Store(tmp_path / "m.sqlite3")
    channel = WeChat.__new__(WeChat)
    channel.media, channel.vision, channel.media_text, channel.by_svrid = LateMedia(tmp_path), FakeVision(), {}, {}
    channel.config = WeChatConfig()
    channel.store, channel.name, channel.closed, channel.follow_ups = store, "wechat", False, {}
    channel.titles = {}
    channel.FOLLOW_UP_DELAYS = (0, 0)
    row = NativeMessage("wxid_peer", 657, 1, "", OWNER, "wxid_peer", kind="image", msg_type=3,
                        media_md5="b" * 32, uuid="u657")
    store.add(Message("wechat", "wxid_peer", "657", OWNER, "我", "", kind="image"))

    async def run():
        await channel._enrich([row])
        assert row.text == "" and row.media == ""          # nothing on disk yet
        channel.media.ready = True
        await asyncio.gather(*channel.follow_ups.values())

    asyncio.run(run())
    saved = store.recent(("wechat", "wxid_peer"), 1)[0]
    assert saved.media.endswith("b" * 32 + ".jpg") and saved.text == "门上贴着感恩节通知"
    assert channel.media_text["u657"] == "门上贴着感恩节通知"


def test_bridge_serves_only_decoded_media(tmp_path):
    from twin.openai_api import MEDIA_NAME
    assert MEDIA_NAME.fullmatch("a" * 32 + ".jpg") and MEDIA_NAME.fullmatch("a" * 32 + "_t.jpg")
    assert not MEDIA_NAME.fullmatch("../config.toml") and not MEDIA_NAME.fullmatch("descriptions.json")


def test_sync_loaded_stores_older_rows_only(tmp_path):
    """Scrolling up in WeChat loads older rows; syncing stores them but leaves newer ones to the live poll."""
    from twin.channels.wechat import WeChat
    from twin.config import AgentConfig
    from twin.memory.store import Store

    class Native:
        owner = OWNER

        def history(self, chat, limit):
            return [NativeMessage(chat, i, i * 1000, f"m{i}", "wxid_peer", OWNER) for i in range(1, 8)]

        def display_name(self, chat):
            return "peer"

    store = Store(tmp_path / "m.sqlite3")
    channel = WeChat.__new__(WeChat)
    channel.media, channel.vision, channel.media_text, channel.by_svrid = None, None, {}, {}
    channel.store, channel.name, channel.native, channel.titles = store, "wechat", Native(), {}
    channel.agent, channel.agent_ids, channel.synced = AgentConfig(), {}, set()
    channel.cursors, channel.ui = {"wxid_peer": 5}, asyncio.Lock()
    store.add(Message("wechat", "wxid_peer", "5", "wxid_peer", "peer", "m5"))
    got = asyncio.run(channel.sync_loaded("wxid_peer"))
    assert got["loaded"] == 7 and got["added"] == 4 and got["oldest"] == 1.0
    assert [m.text for m in store.recent(("wechat", "wxid_peer"), 10)] == ["m1", "m2", "m3", "m4", "m5"]
    assert asyncio.run(channel.sync_loaded("wxid_peer"))["added"] == 0
