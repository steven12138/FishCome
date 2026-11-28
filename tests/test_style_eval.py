import json

from twin.config import Config
from twin.events import Message
from twin.llm import EchoLLM
from twin.memory.store import Store
from twin.style_eval import bigram_f1, moments, run


def conversation(chat="p", start=1000.0):
    rows = []
    t = start
    for i in range(12):
        rows.append(Message("wechat", chat, f"{chat}in{i}", "peer", "对方", f"问题{i}吗", ts=t))
        t += 30
        rows.append(Message("wechat", chat, f"{chat}out{i}", "owner", "我", f"嗯 {i}", ts=t, outgoing=True))
        t += 400
    return rows


def test_bigram_f1_and_moments_respect_history():
    assert bigram_f1("有空 看啥展", "有空啊 看啥展") > 0.6
    assert bigram_f1("完全不同", "abc") == 0
    found = moments(conversation(), per_chat=3)
    assert len(found) == 3 and all(m.reply[0].outgoing and not m.incoming[0].outgoing for m in found)
    assert found[-1].latency == 30
    group = [Message("wechat", "g@chatroom", m.msg_id, m.sender_id, m.sender_name, m.text, ts=m.ts,
                     outgoing=m.outgoing, is_group=True) for m in conversation("g@chatroom")]
    assert moments(group, per_chat=3) == []


async def test_style_eval_replays_without_future_data(tmp_path):
    cfg = Config(tmp_path, {})
    store = Store(tmp_path / "s.sqlite")
    for m in conversation():
        store.add(m)
    seen = []

    class Spy(EchoLLM):
        async def complete(self, system, prompt):
            scene = json.loads(prompt)
            seen.append(max([h["ts"] for h in scene.get("history", [])] or [0]))
            return await super().complete(system, prompt)

    out = tmp_path / "report.json"
    report = await run(cfg, store, Spy(), None, 2, ablate=True, out=out, printer=lambda *_: None)
    assert report["summary"]["style"]["moments"] == 2 and report["summary"]["none"]["moments"] == 2
    assert out.exists()
    # Each replay only saw messages before its own moment.
    last_two = [m.ts for m in conversation() if not m.outgoing][-2:]
    assert max(seen) < last_two[-1]


def test_reply_rate_bubble_limit_and_preamble_filter():
    from twin.agent import Decision, bubble_limit, bubbles
    from twin.memory.style import Style
    rows = conversation()
    # One unanswered burst at the end.
    rows.append(Message("wechat", "p", "late", "peer", "对方", "还在吗", ts=rows[-1].ts + 100))
    rows.append(Message("wechat", "p", "late2", "owner", "我", "在", ts=rows[-1].ts + 99999, outgoing=True))
    style = Style.learn(rows)
    assert style.incoming_bursts == 13 and style.replied_bursts == 12
    assert style.stats()["reply_rate"] == 0.92

    style.sizes = [2, 2, 3, 1, 2]
    assert bubble_limit(style, Decision("ack", "x")) == 2
    assert bubble_limit(style, Decision("answer", "x")) == 3
    assert bubble_limit(style, Decision("answer", "x", tone="tense")) == 2
    assert bubble_limit(Style(), Decision("ack", "x")) == 1

    raw = "（作为主人）的回复：\n「真 nb」\n有一种看学生会的感觉"
    assert bubbles(raw, Style(), 4) == ["真 nb", "有一种看学生会的感觉"]
    assert bubbles("以下是回复：\n好好好", Style(), 4) == ["好好好"]


def test_style_card_records_how_the_owner_addresses_someone():
    from twin.memory.style import Style
    rows = []
    t = 1000.0
    for i, text in enumerate(["您加油", "您忙", "好好", "您到了叫我"]):
        rows.append(Message("wechat", "e", f"i{i}", "peer", "长辈", "嗯", ts=t)); t += 10
        rows.append(Message("wechat", "e", f"o{i}", "owner", "我", text, ts=t, outgoing=True)); t += 500
    assert Style.learn(rows).card()["address"] == "您"
