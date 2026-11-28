from twin.channels.wechat import to_event
from wxkit.parse import NativeMessage, parse_content

ROOM = "123@chatroom"


def quote(reply, fromusr, chatusr, name, content, refer_type="1", account="wxid_peer"):
    chat = f"<chatusr>{chatusr}</chatusr>" if chatusr else ""
    return (f'{account}:\n<?xml version="1.0"?>\n<msg>\n\t<appmsg appid="" sdkver="0">\n'
            f"\t\t<title>{reply}</title>\n\t\t<type>57</type>\n\t\t<appattach><aeskey /></appattach>\n"
            f"\t\t<refermsg>\n\t\t\t<type>{refer_type}</type>\n\t\t\t<svrid>1</svrid>\n"
            f"\t\t\t<fromusr>{fromusr}</fromusr>\n\t\t\t{chat}<displayname>{name}</displayname>\n"
            f"\t\t\t<content>{content}</content>\n\t\t</refermsg>\n\t</appmsg>\n</msg>")


def test_plain_text_passes_through():
    assert parse_content("哦哦，道路救援的啊", ROOM) == {"text": "哦哦，道路救援的啊", "kind": "text"}
    assert parse_content("a:\nb", ROOM)["text"] == "a:\nb"


def test_quote_reply_in_group_names_quoted_person():
    got = parse_content(quote("我们比较需要这个", ROOM, "wxid_me", "老师好", "还以为是救人的"), ROOM)
    assert got["text"] == "我们比较需要这个" and got["kind"] == "text"
    assert got["quote_sender"] == "wxid_me" and got["quote"] == "老师好: 还以为是救人的"
    # Private-style quote: fromusr is the person, no chatusr.
    got = parse_content(quote("纳尼", "wxid_x", "", "鸣时", "哈哈"), ROOM)
    assert got["quote_sender"] == "wxid_x"
    # Quoting an image: the escaped image XML becomes a placeholder; entities are decoded.
    got = parse_content(quote("这啥 &amp; 那啥", ROOM, "wxid_x", "鸣时",
                              "&lt;?xml version=\"1.0\"?&gt;&lt;msg&gt;&lt;img aeskey=\"x\"/&gt;", "3"), ROOM)
    assert got["text"] == "这啥 & 那啥" and got["quote"] == "鸣时: [图片]"


def test_other_app_messages_keep_a_labelled_title():
    link = 'wxid_a:\n<?xml version="1.0"?><msg><appmsg><title>一篇文章</title><type>5</type></appmsg></msg>'
    assert parse_content(link, ROOM) == {"text": "[链接] 一篇文章", "kind": "link"}
    img = 'wxid_a:\n<?xml version="1.0"?><msg><img aeskey="x" /></msg>'
    assert parse_content(img, ROOM)["kind"] == "image"


def test_native_message_carries_quote_and_nickname():
    m = NativeMessage(ROOM, 7, 1_795_000_000_000, "我们比较需要这个", "wxid_peer", "wxid_me",
                      is_group=True, sender_name="潜行之龟", quote_sender="wxid_me",
                      quote="老师好: 还以为是救人的", reply_to_me=True)
    msg = to_event(m, "wechat", "wxid_me", "群", "我")
    assert msg.reply_to_me and msg.quote.startswith("老师好") and msg.sender_name == "潜行之龟"
    assert not msg.outgoing and msg.sender_id == "wxid_peer"
