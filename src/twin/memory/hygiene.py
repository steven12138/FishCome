"""Keep machine-written text out of the owner's style samples.

Before Twin, the owner ran another AI bot on the same account (a "cat-girl"
persona whose lines end in 喵 — "带喵就是在用猫娘形态"). Those lines are stored
as the owner's outgoing messages and would teach Twin to talk like that bot.

`foreign_ai(messages, markers)` returns the ids of outgoing lines that came from
such a bot: any line carrying a marker, plus lines sent within a few seconds of
one in the same burst (the bot sends its multi-bubble answers in quick
succession; the owner's own interjections come slower). Test pings from the
earlier pipeline are excluded too. `quarantine(store, markers)` marks them
`by_agent=True`, which every style statistic and example retrieval already skips.
"""

from __future__ import annotations

import json
import re

from ..events import Message
from .store import Store

TEST = re.compile(r"^(?:HelloWorld|hello ?world|test|1|这是一条.*测试消息.*|接收校验.*|程序接受|英文 中文 hello|123123)[。.!！]?$",
                  re.I)
BURST_GAP = 6.0
# The owner commenting on the bot ("笑死您先忽略ai") is human even right next to it.
HUMAN = re.compile(r"\bai\b|AI|真人|忽略|笑死|同学", re.I)


def foreign_ai(messages: list[Message], markers: list[str]) -> set[str]:
    if not markers:
        return {m.msg_id for m in messages if m.outgoing and not m.by_agent and TEST.match(m.text.strip())}
    marker = re.compile("|".join(re.escape(x) for x in markers))
    flagged: set[str] = set()
    ordered = sorted(messages, key=lambda m: m.ts)
    for i, m in enumerate(ordered):
        if not m.outgoing or m.by_agent:
            continue
        text = m.text.strip()
        if TEST.match(text):
            flagged.add(m.msg_id)
        elif marker.search(text):
            flagged.add(m.msg_id)
            # Spread to the quick neighbours of this line in the same burst.
            for step in (-1, 1):
                j, prev = i + step, m
                while 0 <= j < len(ordered):
                    n = ordered[j]
                    if not n.outgoing or n.by_agent or abs(n.ts - prev.ts) > BURST_GAP:
                        break
                    if HUMAN.search(n.text):
                        break
                    flagged.add(n.msg_id)
                    prev, j = n, j + step
    return flagged


def quarantine(store: Store, markers: list[str]) -> dict[str, int]:
    """Mark foreign-AI and test lines in every chat; returns counts per chat."""
    counts: dict[str, int] = {}
    for key in store.chats():
        messages = store.recent(key, 5000)
        ids = foreign_ai(messages, markers)
        if not ids:
            continue
        with store.db:
            for m in messages:
                if m.msg_id in ids and not m.by_agent:
                    payload = json.dumps({**_asdict(m), "by_agent": True}, ensure_ascii=False)
                    store.db.execute("UPDATE messages SET payload=? WHERE channel=? AND chat=? AND id=?",
                                     (payload, *key, m.msg_id))
                    counts[key[1]] = counts.get(key[1], 0) + 1
    return counts


def _asdict(m: Message) -> dict:
    from dataclasses import asdict
    return asdict(m)
