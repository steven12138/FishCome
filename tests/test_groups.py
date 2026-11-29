from dataclasses import replace


from twin.config import Config
from twin.events import Message
from twin.group import evaluate
from twin.memory.store import Store


def group_msg(i, text, ts=1000, *, outgoing=False, by_agent=False,
              mentions=False, reply=False, kind="text", sender="peer"):
    return Message("wechat", "g", str(i), "owner" if outgoing else sender,
                   "我" if outgoing else "对方", text, ts=ts, outgoing=outgoing,
                   by_agent=by_agent, is_group=True, mentions_me=mentions,
                   reply_to_me=reply, kind=kind)


def config(tmp_path, mode="relevant"):
    cfg = Config(tmp_path, {})
    cfg.groups.mode = mode
    cfg.groups.threshold = 4.0
    cfg.groups.window = 24
    cfg.groups.cooldown_minutes = 10
    cfg.agent.owner_name = "subit"
    cfg.contacts["wechat:g"] = {"aliases": ["subit"], "agent_names": ["twin"]}
    return cfg


def test_direct_mention_always_wakes(tmp_path):
    cfg = config(tmp_path)
    message = group_msg(1, "今晚谁有空", mentions=True)
    result = evaluate(message, [message], cfg)
    assert result.wake and "直接点名" in result.reasons[0]


def test_name_and_question_wakes(tmp_path):
    cfg = config(tmp_path)
    message = group_msg(3, "subit 你觉得呢", ts=1010)
    history = [
        group_msg(1, "周日去爬山", ts=1000, outgoing=True),
        group_msg(2, "好啊", ts=1005),
        message,
    ]
    result = evaluate(message, history, cfg)
    assert result.wake
    assert result.score >= cfg.groups.threshold
    assert "提到本人名字" in result.reasons


def test_side_chatter_stays_quiet(tmp_path):
    cfg = config(tmp_path)
    history = [group_msg(1, "周日去爬山", ts=1000, outgoing=True)]
    history += [group_msg(i, "哈哈哈", ts=1000 + i) for i in range(2, 8)]
    message = group_msg(9, "笑死", ts=1008)
    history.append(message)
    result = evaluate(message, history, cfg)
    assert not result.wake
    assert result.score < cfg.groups.threshold


def test_mentions_mode_ignores_name_without_at(tmp_path):
    cfg = config(tmp_path, mode="mentions")
    message = group_msg(2, "subit 你觉得呢", ts=1010)
    history = [group_msg(1, "周日去爬山", ts=1000, outgoing=True), message]
    result = evaluate(message, history, cfg)
    assert not result.wake
    assert result.score >= cfg.groups.threshold


def test_observe_mode_never_wakes(tmp_path):
    cfg = config(tmp_path, mode="observe")
    message = group_msg(2, "twin 在吗", mentions=True)
    result = evaluate(message, [message], cfg)
    assert not result.wake


def test_at_someone_else_is_penalized(tmp_path):
    cfg = config(tmp_path)
    message = group_msg(2, "@小明 你觉得呢", ts=1010)
    result = evaluate(message, [message], cfg)
    assert not result.wake
    assert "在 @ 别人" in result.reasons


def test_relevance_is_persisted(tmp_path):
    cfg = config(tmp_path)
    store = Store(tmp_path / "messages.sqlite3")
    message = group_msg(2, "subit 在吗", ts=1010, mentions=True)
    store.add(message)
    result = evaluate(message, [message], cfg)
    store.log_relevance(message, result)
    rows = store.relevance(("wechat", "g"))
    assert rows[-1]["msg_id"] == "2" and rows[-1]["wake"] is True
    assert rows[-1]["reasons"]
    store.db.close()


def test_owner_thread_continuation_scores_but_side_chatter_does_not(tmp_path):
    cfg = config(tmp_path)
    history = [group_msg(1, "这周六去不去香山", ts=1000),
               group_msg(2, "我看看天气", ts=1100, outgoing=True)]
    follow = group_msg(3, "那就周六早上八点集合吧", ts=1100 + 3600)
    result = evaluate(follow, history + [follow], cfg)
    assert result.features["owner_thread"] and "接着本人参与的那段对话" in result.reasons
    # A follow-up question in the owner's thread crosses the threshold.
    question = group_msg(4, "你那边天气咋样？", ts=1100 + 300)
    assert evaluate(question, history + [question], cfg).wake
    # Several other people talking since the owner spoke: not the owner's thread anymore.
    chatter = history + [group_msg(10 + i, f"闲聊{i}", ts=1200 + i) for i in range(3)]
    late = group_msg(20, "那就周六早上八点集合吧", ts=1300)
    assert not evaluate(late, chatter + [late], cfg).features["owner_thread"]


def test_recently_quoted_group_member_gets_look_without_waking_for_everyone(tmp_path):
    cfg = config(tmp_path)
    first = replace(group_msg(1, "学校在拿测速枪抓电动车", ts=1000),
                    sender_id="peerA", sender_name="甲")
    owner = replace(group_msg(2, "这么神秘", ts=1100, outgoing=True),
                    quote="甲: 学校在拿测速枪抓电动车")
    response = replace(group_msg(3, "基米奈碳😭", ts=2500), sender_id="peerA", sender_name="甲")
    followup = evaluate(response, [first, owner], cfg)
    assert followup.wake and followup.features["quoted_participant"]
    assert not evaluate(replace(response, sender_id="peerB"), [first, owner], cfg).wake
    assert not evaluate(replace(response, text="哈哈哈"), [first, owner], cfg).wake


def test_question_mark_right_after_our_message_is_for_us(tmp_path):
    cfg = config(tmp_path)
    ours = group_msg(1, "标一下就行 不用断", ts=1000, outgoing=True, by_agent=True)
    q = group_msg(2, "？", ts=1060)
    result = evaluate(q, [ours, q], cfg)
    assert result.wake and result.features["responding_to_me"]
