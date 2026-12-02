"""WeChat's built-in smileys ("[捂脸]", "[Facepalm]") as the model reads and writes them.

They arrive as plain text codes in the sender's language, so the model would otherwise guess
what "[Facepalm]" looks like. Incoming codes are shown in their Chinese form with a short note
on the picture; outgoing text drops any note the writer copied and uses the Chinese codes,
which WeChat draws for every reader.
"""

from __future__ import annotations

import re

from wxkit import smileys

NOTE = "（小黄脸：{}）"
_NOTE = re.compile(r"（小黄脸：[^）]*）")


def annotate(text: str) -> str:
    """Codes in Chinese, each smiley described once, after the run of codes it appears in."""
    found = smileys.find(text)
    if not found:
        return text
    out, last, seen, pending = [], 0, set(), []
    for i, (start, end, smiley) in enumerate(found):
        out.append(text[last:start])
        out.append(smiley.code)
        if smiley.name not in seen:
            seen.add(smiley.name)
            pending.append(smiley.look)
        last = end
        run_continues = i + 1 < len(found) and found[i + 1][0] == end
        if pending and not run_continues:
            out.append("".join(NOTE.format(look) for look in pending))
            pending = []
    out.append(text[last:])
    return "".join(out)


def outgoing(text: str) -> str:
    return smileys.normalize(_NOTE.sub("", text))


def strip(text: str) -> str:
    return smileys.strip(text)


def writer_note() -> str:
    names = "".join(s.code for s in smileys.SMILEYS if s.common)
    return ("微信自带的小黄脸：在话里写半角方括号加名字，对方看到的就是那个表情，比如 [捂脸] [旺柴] [裂开]。"
            "聊天记录里小黄脸后面的括号写了它长什么样，那是给你看的，不要照抄。"
            "合适时偶尔点缀一个，不要每条都带，也不要解释表情。能用的：" + names)
