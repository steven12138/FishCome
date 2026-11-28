"""Infer broad topics from repeated owner-authored mentions on distinct occasions."""
import re
from collections import defaultdict
from datetime import date

# Public topic names are safe to carry between conversations. Contact names,
# verbatim chat phrases and one-off mentions never become global interests.
TOPICS = {
    "AI 和语言模型": r"\b(?:ai|agi|llms?|gpt\w*|agents?|claude|deepseek|dpsk)\b|大模型|人工智能",
    "软件开发": r"\b(?:git|commit|python|linux|github|rust|coding)\b|写代码|编程|开源",
    "计算机理论": r"算法|数据结构|复杂度|图灵|计算理论",
    "科研写作": r"论文|投稿|审稿|文献|实验结果",
    "音乐": r"唱歌|编曲|乐队|吉他|演唱会",
    "摄影": r"摄影|镜头|相机|拍照",
    "游戏": r"打游戏|游戏|主机游戏|steam",
}
PATTERNS = {topic: re.compile(pattern, re.I | re.ASCII)
            for topic, pattern in TOPICS.items()}


def learned_topics(history):
    occasions = defaultdict(set)
    counts = defaultdict(int)
    for m in history:
        if not m.outgoing or m.by_agent or m.kind != "text":
            continue
        for topic, pattern in PATTERNS.items():
            if pattern.search(m.text):
                counts[topic] += 1
                occasions[topic].add((m.key, date.fromtimestamp(m.ts)))
    return [t for t in sorted(counts, key=counts.get, reverse=True)
            if counts[t] >= 3 and len(occasions[t]) >= 2]


def mentions_topic(topic, text):
    if topic.casefold() in text.casefold():
        return True
    pattern = PATTERNS.get(topic)
    return bool(pattern and pattern.search(text))
