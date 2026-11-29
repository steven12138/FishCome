"""Sample the owner's WeChat turns and turn them into a compact style profile.

The native adapter can only read messages the client has loaded, so this samples
recent private conversations rather than the full archive (the message database
key is still unavailable).  Everything stays local; `--apply` writes the
generated persona into config.toml after backing it up.
"""

from __future__ import annotations

import json
import re
import statistics
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

import tomli_w
import tomllib

from wxkit.native import NativeError, WeChatNative
from .config import Config
from .events import Message
from .memory.store import Store
from .memory.style import Style

TEST_MARKERS = ("联调", "接入测试", "后台发送校验", "发送定位", "clickwx",
                "收发并行校验", "Python 后台发送验证")
MARKUP = re.compile(r"<[^>]{0,300}>|&(?:lt|gt|amp|quot|#\d+);|https?://")
PARTICLES = ("啊", "呀", "呢", "吧", "嘛", "哈", "嗯", "哦", "噢", "诶", "唉",
             "哎", "啦", "咯", "嘿", "emmm", "hhh", "233")
EMOJI = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF]")
PUNCT = "。！？!?…~～"
STOPWORDS = {"就是", "这个", "那个", "什么", "怎么", "可以", "不是", "没有", "还是",
             "然后", "现在", "已经", "因为", "所以", "但是", "如果", "我们", "你们",
             "他们", "自己", "一个", "一下", "有点", "感觉", "其实", "可能", "应该"}


@dataclass
class StyleProfile:
    sample_chats: int = 0
    sample_messages: int = 0
    owner_messages: int = 0
    unique_messages: int = 0
    median_chars: float = 0
    p90_chars: float = 0
    short_ratio: float = 0
    long_ratio: float = 0
    median_bubbles: float = 0
    no_ending_ratio: float = 0
    endings: list = field(default_factory=list)
    particles: list = field(default_factory=list)
    emoji_top: list = field(default_factory=list)
    emoji_per_100: float = 0
    question_ratio: float = 0
    exclaim_ratio: float = 0
    latin_ratio: float = 0
    median_latency: float = 0
    common_messages: list = field(default_factory=list)
    common_grams: list = field(default_factory=list)
    per_chat: list = field(default_factory=list)
    habits: dict = field(default_factory=dict)
    persona: str = ""


def _clean(text: str) -> str:
    return " ".join(text.split())


def _is_test(text: str) -> bool:
    return any(marker in text for marker in TEST_MARKERS)


def _is_junk(text: str) -> bool:
    """Skip quoted/app payloads, HTML entities and bare URLs."""
    if not text:
        return True
    if MARKUP.search(text):
        return True
    if text.count("<") + text.count(">") >= 2:
        return True
    if len(text) > 300 and " " not in text:
        return True
    return False


def _median(values, default=0.0):
    return float(statistics.median(values)) if values else default


def collect(native: WeChatNative, store: Store, max_chats: int, per_chat: int,
            include_groups: bool = True, progress=None):
    """Read the messages the client has loaded, chat by chat, like scrolling the chat list.

    Chats with unread messages are skipped so reading never marks anything as read.
    """
    samples: list[tuple[str, str, list[Message]]] = []
    for chat, unread in native.readable_chats(2000, include_groups):
        if len(samples) >= max_chats:
            break
        if unread:
            continue
        try:
            title = native.display_name(chat)
            rows = native.history(chat, per_chat)
        except (NativeError, OSError):
            continue
        messages: list[Message] = []
        for row in rows:
            text = _clean(row.text) if row.kind == "text" else row.text
            if row.kind == "text" and (_is_junk(text) or _is_test(text)):
                continue
            outgoing = row.sender == native.owner
            sender_name = (native.owner_name if outgoing else
                           (native.display_name(row.sender) if not row.is_group else
                            (row.sender_name or native.display_name(row.sender))))
            message = Message(
                "wechat", chat, str(row.local_id), row.sender, sender_name, text,
                ts=row.timestamp_ms / 1000 if row.timestamp_ms else time.time(),
                outgoing=outgoing, is_group=row.is_group, mentions_me=row.mentions_me,
                reply_to_me=row.reply_to_me, kind=row.kind, chat_title=title, quote=row.quote)
            store.add(message)
            messages.append(message)
        if progress:
            progress(f"{title}: {len(messages)} 条，其中我 {sum(m.outgoing for m in messages)} 条")
        if sum(message.outgoing for message in messages) >= 2:
            samples.append((chat, title, messages))
        time.sleep(0.05)
    return samples


def analyze(samples: list[tuple[str, str, list[Message]]]) -> StyleProfile:
    profile = StyleProfile()
    owner = [message for _, _, messages in samples for message in messages
             if message.outgoing and not message.by_agent and message.text and message.kind == "text"]
    texts = [message.text for message in owner]
    if not texts:
        return profile
    lengths = [len(text) for text in texts]
    profile.sample_chats = len(samples)
    profile.sample_messages = sum(len(messages) for _, _, messages in samples)
    profile.owner_messages = len(texts)
    profile.unique_messages = len(set(texts))
    profile.median_chars = _median(lengths)
    profile.p90_chars = float(statistics.quantiles(lengths, n=10)[8]) if len(lengths) > 2 else max(lengths)
    profile.short_ratio = sum(1 for value in lengths if value <= 6) / len(lengths)
    profile.long_ratio = sum(1 for value in lengths if value >= 40) / len(lengths)
    profile.question_ratio = sum(1 for text in texts if "?" in text or "？" in text) / len(texts)
    profile.exclaim_ratio = sum(1 for text in texts if "!" in text or "！" in text) / len(texts)
    profile.latin_ratio = sum(1 for text in texts if re.search(r"[A-Za-z]{2,}", text)) / len(texts)
    profile.no_ending_ratio = sum(
        1 for text in texts if text and text[-1] not in PUNCT) / len(texts)
    profile.endings = Counter(text[-1] for text in texts if text and text[-1] in PUNCT).most_common(5)
    profile.particles = [(particle, sum(text.count(particle) for text in texts))
                         for particle in PARTICLES]
    profile.particles = [item for item in sorted(profile.particles, key=lambda item: -item[1])
                         if item[1] > 0][:8]
    emoji = Counter(char for text in texts for char in EMOJI.findall(text))
    profile.emoji_top = emoji.most_common(8)
    profile.emoji_per_100 = 100 * sum(emoji.values()) / len(texts)
    profile.common_messages = [(text, count) for text, count in Counter(texts).most_common(20)
                               if count >= 2][:12]
    grams = Counter()
    for text in texts:
        compact = "".join(char for char in text if char.strip() and char not in PUNCT)
        for size in (2, 3, 4):
            grams.update(compact[index:index + size]
                         for index in range(max(0, len(compact) - size + 1)))
    profile.common_grams = [
        (gram, count) for gram, count in grams.most_common(120)
        if count >= 3 and gram not in STOPWORDS
        and not any(char in "<>&;/\\" for char in gram)
        and not (gram.isascii() and not gram.isalpha())
    ][:20]

    history = [m for _, _, messages in samples for m in messages]
    style = Style.learn(history)
    profile.median_bubbles = _median(style.sizes, 1)
    profile.median_latency = _median(style.latencies)
    profile.habits = {
        "honorific": sum("您" in t for t in texts),
        "open_paren_end": sum(t.endswith("（") for t in texts),
        "oh_opener": sum(t.startswith(("哦", "噢")) for t in texts),
        "multi_burst_rate": style.stats()["multi_bubble_rate"],
    }
    for chat, title, messages in samples:
        own = [m for m in messages if m.outgoing and not m.by_agent and m.kind == "text" and m.text]
        if own:
            profile.per_chat.append({
                "chat": chat, "title": title, "messages": len(messages),
                "owner": len(own), "median_chars": _median([len(message.text) for message in own]),
            })
    profile.per_chat.sort(key=lambda item: -item["owner"])
    profile.per_chat = profile.per_chat[:12]
    profile.persona = _persona(profile)
    return profile


def _persona(profile: StyleProfile) -> str:
    lines = []
    if profile.median_chars <= 6:
        lines.append(f"我习惯用很短的句子，单条中位 {profile.median_chars:.0f} 字，能一句说清就不展开。")
    elif profile.median_chars <= 12:
        lines.append(f"我以短句为主，单条中位 {profile.median_chars:.0f} 字。")
    elif profile.median_chars <= 25:
        lines.append(f"我说话长度中等，单条中位 {profile.median_chars:.0f} 字。")
    else:
        lines.append(f"我常写较长的句子，单条中位 {profile.median_chars:.0f} 字。")
    if profile.habits["multi_burst_rate"] >= .2:
        lines.append(f"有时边想边发，约 {profile.habits['multi_burst_rate']:.0%} 的发言会拆成几条。")
    elif profile.median_bubbles <= 1.2:
        lines.append("单条发完的情况更多。")
    else:
        lines.append(f"我常连发 {profile.median_bubbles:.0f} 条左右。")
    if profile.no_ending_ratio >= 0.55:
        lines.append("句末通常不加句号。")
    elif profile.endings:
        lines.append("常用句末标点：" + "、".join(f"“{char}”" for char, _ in profile.endings[:3]) + "。")
    particles = [item[0] for item in profile.particles[:4]]
    if particles:
        lines.append("常用语气词：" + "、".join(particles) + "。")
    if profile.emoji_per_100 < 3:
        lines.append("很少用 emoji。")
    elif profile.emoji_top:
        lines.append("偶尔用这些 emoji：" + " ".join(char for char, _ in profile.emoji_top[:5]) + "。")
    if profile.question_ratio >= 0.3:
        lines.append("常直接问对方，不绕。")
    if profile.latin_ratio >= 0.15:
        lines.append("会自然夹杂英文缩写或英文词。")
    if profile.median_latency and profile.owner_messages >= 20:
        seconds = profile.median_latency
        if seconds < 60:
            lines.append(f"回复间隔中位约 {seconds:.0f} 秒。")
        else:
            lines.append(f"回复间隔中位约 {seconds/60:.1f} 分钟。")
    common = [text for text, count in profile.common_messages
              if len(text) <= 10 and count >= 2][:3]
    if common:
        lines.append("常用短句：" + "、".join(f"“{text}”" for text in common) + "。")
    if profile.habits["open_paren_end"] >= 5:
        lines.append("有时会在句末留一个“（”。")
    if profile.habits["oh_opener"] >= 5:
        lines.append("接话时偶尔用“哦”起头。")
    if profile.habits["honorific"] >= 5:
        lines.append("部分聊天里用“您”；称呼跟着和这个人的记录走。")
    if profile.p90_chars >= 2 * profile.median_chars:
        lines.append("需要讲清楚时也会展开，不必把每一句都截短。")
    return "\n".join(lines)


def _report(profile: StyleProfile) -> str:
    lines = [
        "# 微信表达风格报告", "",
        f"- 采样会话：{profile.sample_chats}",
        f"- 采样消息：{profile.sample_messages}",
        f"- 本人消息：{profile.owner_messages}（去重 {profile.unique_messages}）",
        f"- 单条长度：中位 {profile.median_chars:.1f} 字，p90 {profile.p90_chars:.0f} 字",
        f"- 短句（≤6 字）占比：{profile.short_ratio:.0%}；长句（≥40 字）占比：{profile.long_ratio:.0%}",
        f"- 每轮气泡数中位：{profile.median_bubbles:.1f}",
        f"- 句末不加标点：{profile.no_ending_ratio:.0%}",
        f"- 问句占比：{profile.question_ratio:.0%}；感叹句占比：{profile.exclaim_ratio:.0%}",
        f"- 含英文的条数：{profile.latin_ratio:.0%}",
        f"- emoji：每百条约 {profile.emoji_per_100:.1f} 个",
        f"- 回复间隔中位：{profile.median_latency:.0f} 秒",
        "", "## 句末标点", "",
        "、".join(f"{char}（{count}）" for char, count in profile.endings) or "（几乎没有）",
        "", "## 语气词", "",
        "、".join(f"{word}（{count}）" for word, count in profile.particles) or "（无明显）",
        "", "## 常用短句", "",
    ]
    for text, count in profile.common_messages:
        lines.append(f"- {text!r} × {count}")
    lines += ["", "## 高频片段", ""]
    for gram, count in profile.common_grams:
        lines.append(f"- {gram!r} × {count}")
    lines += ["", "## 按会话", ""]
    for item in profile.per_chat:
        lines.append(f"- {item['title']}：本人 {item['owner']} 条，中位 {item['median_chars']:.0f} 字")
    lines += ["", "## 建议 persona", "", "```text", profile.persona, "```", ""]
    return "\n".join(lines)


def apply_persona(root: Path, persona: str) -> Path:
    path = root / "config.toml"
    if path.exists():
        backup = root / f"config.toml.bak-{int(time.time())}"
        backup.write_text(path.read_text(encoding="utf-8"))
    data = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    data.setdefault("agent", {})["persona"] = persona
    path.write_text(tomli_w.dumps(data), encoding="utf-8")
    return path


def run_style_report(cfg: Config, max_chats: int = 25, per_chat: int = 200,
                     apply: bool = False, from_store: bool = False) -> dict:
    store = Store(cfg.data_dir / "messages.sqlite3")
    try:
        if from_store:
            chats = [key for key in store.chats() if key[0] == "wechat"]
        else:
            from .channels.wechat import native_for
            native = native_for(cfg)
            try:
                chats = [("wechat", chat) for chat, _, _ in collect(native, store, max_chats, per_chat)]
            finally:
                native.close()
        samples = []
        for key in chats:
            rows = store.recent(key, per_chat)
            if rows:
                samples.append((key[1], rows[-1].chat_title or key[1], rows))
        profile = analyze(samples)
        if not profile.owner_messages:
            raise NativeError("没有采到本人消息；确认微信在后台且会话已加载")
        report_path = cfg.data_dir / "style-report.md"
        profile_path = cfg.data_dir / "style-profile.json"
        persona_path = cfg.data_dir / "style-persona.txt"
        report_path.write_text(_report(profile), encoding="utf-8")
        profile_path.write_text(json.dumps(asdict(profile), ensure_ascii=False, indent=2),
                                encoding="utf-8")
        persona_path.write_text(profile.persona + "\n", encoding="utf-8")
        result = {
            "chats": profile.sample_chats, "messages": profile.sample_messages,
            "owner_messages": profile.owner_messages, "persona": profile.persona,
            "report": str(report_path), "profile": str(profile_path),
        }
        if apply:
            result["config"] = str(apply_persona(cfg.root, profile.persona))
        return result
    finally:
        store.db.close()
