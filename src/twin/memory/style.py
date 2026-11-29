"""The owner's expression habits, learned from their own human-typed messages.

People talk differently to different people, so style is kept per chat and
blended with the owner's global habits only where the chat has too few samples:

* `Style.learn(history)` reads one chat (or many, split by chat) and records the
  owner's bubbles, how many bubbles a turn has, typing speed, reply latency
  (split into "already talking" vs "cold" replies) and (their burst -> my
  reply) pairs for example retrieval.
* `Style.card(baseline)` describes this chat's habits relative to the owner's
  baseline: length, bubbles, punctuation, emoji, laughter, and the phrases the
  owner uses noticeably more with this person than with everyone else.
* `blend(contact, baseline)` returns the style the runtime actually uses:
  contact numbers when there are enough samples, otherwise the baseline; and
  examples from this chat ranked ahead of examples from other chats.

Agent output, forwarded text and previews never count as the owner's samples.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from math import log, log1p
from statistics import median

from ..events import Message

ACTIVE_WINDOW = 600      # owner spoke within 10 min before the incoming burst
MAX_LATENCY = 6 * 3600   # longer gaps are a new conversation, not a reply
BURST_GAP = 90
MIN_CONTACT_SAMPLES = 15
EMOJI = re.compile("[\U0001F300-\U0001FAFF☀-➿]|\\[[一-鿿]{1,4}\\]")
LAUGH = re.compile(r"哈{2,}|h{3,}|233+|笑死|xswl|草|lol|hhh", re.I)
ENDINGS = "。！？?!~～…"


def grams(text: str) -> Counter[str]:
    s = "".join(text.casefold().split())
    return Counter(s[i:i+2] for i in range(max(1, len(s)-1))) if s else Counter()


def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * (len(ordered) - 1) + 0.5))]


def _phrases(texts: list[str]) -> Counter[str]:
    counts: Counter[str] = Counter()
    for text in texts:
        compact = "".join(ch for ch in text if not ch.isspace())
        seen = set()
        for n in (2, 3, 4):
            for i in range(len(compact) - n + 1):
                gram = compact[i:i+n]
                if any(ch in ENDINGS + "，,。.、" for ch in gram) or gram in seen:
                    continue
                seen.add(gram)
                counts[gram] += 1
    return counts


@dataclass
class Pair:
    incoming: str
    reply: list[str]
    chat: tuple[str, str]
    latency: float
    active: bool
    context: str = ""


@dataclass
class Style:
    own: list[str] = field(default_factory=list)
    latencies: list[float] = field(default_factory=list)
    active_latencies: list[float] = field(default_factory=list)
    speeds: list[float] = field(default_factory=list)
    sizes: list[int] = field(default_factory=list)
    pairs: list[Pair] = field(default_factory=list)
    scope: str = "contact"        # contact | blended | global
    contact_samples: int = 0
    incoming_bursts: int = 0      # bursts from the other side...
    replied_bursts: int = 0       # ...that the owner answered (within MAX_LATENCY)

    @classmethod
    def learn(cls, history: list[Message]) -> "Style":
        style = cls()
        bursts: list[list[Message]] = []
        for msg in sorted(history, key=lambda m: (m.key, m.ts)):
            last = bursts[-1][-1] if bursts else None
            if (last is None or last.sender_id != msg.sender_id or last.key != msg.key or
                    (last.outgoing, last.by_agent) != (msg.outgoing, msg.by_agent) or
                    msg.ts - last.ts > BURST_GAP):
                bursts.append([])
            bursts[-1].append(msg)
        last_owner: dict[tuple[str, str], float] = {}
        for i, burst in enumerate(bursts):
            key = burst[0].key
            if not burst[0].outgoing and burst[0].kind != "system":
                following = bursts[i+1] if i + 1 < len(bursts) else None
                if following is not None and following[0].key == key:
                    style.incoming_bursts += 1
                    if (following[0].outgoing and not following[0].by_agent
                            and following[0].ts - burst[-1].ts <= MAX_LATENCY):
                        style.replied_bursts += 1
            if not burst[0].outgoing or burst[0].by_agent:
                continue
            own = [m for m in burst if m.kind == "text" and m.text]
            if not own:
                continue
            texts = [m.text for m in own]
            style.own.extend(texts)
            style.sizes.append(len(own))
            for a, b in zip(own, own[1:]):
                gap = b.ts - a.ts
                if 0.5 <= gap <= 60:
                    style.speeds.append(len(b.text) / gap)
            previous = bursts[i-1] if i else None
            if previous and previous[0].key == key and not previous[-1].outgoing:
                gap = own[0].ts - previous[-1].ts
                if 0 <= gap <= MAX_LATENCY:
                    active = previous[0].ts - last_owner.get(key, float("-inf")) <= ACTIVE_WINDOW
                    style.latencies.append(gap)
                    if active:
                        style.active_latencies.append(gap)
                    before = bursts[i-2] if i >= 2 else []
                    context = " ".join(m.text for m in before[-3:] if m.text and m.key == key)
                    style.pairs.append(Pair(" ".join(m.text for m in previous), texts, key, gap, active,
                                            context=context))
            last_owner[key] = own[-1].ts
        style.contact_samples = len(style.own)
        return style

    # -- description ------------------------------------------------------
    def stats(self) -> dict:
        n = len(self.own)
        if not n:
            return {"owner_samples": 0}
        lengths = [len(s) for s in self.own]
        return {
            "owner_samples": n,
            "median_chars": median(lengths),
            "p90_chars": _quantile(lengths, 0.9),
            "median_bubbles": median(self.sizes) if self.sizes else 1,
            "multi_bubble_rate": round(sum(s > 1 for s in self.sizes) / len(self.sizes), 2) if self.sizes else 0,
            "period_rate": round(sum(s.endswith("。") for s in self.own) / n, 2),
            "no_ending_punct_rate": round(sum(s[-1] not in ENDINGS for s in self.own) / n, 2),
            "question_rate": round(sum(("?" in s or "？" in s) for s in self.own) / n, 2),
            "emoji_rate": round(sum(bool(EMOJI.search(s)) for s in self.own) / n, 2),
            "laugh_rate": round(sum(bool(LAUGH.search(s)) for s in self.own) / n, 2),
            "endings": Counter(s[-1] for s in self.own if s[-1] in ENDINGS).most_common(3),
            "median_latency_s": _quantile(self.latencies, 0.5),
            "reply_rate": (round(self.replied_bursts / self.incoming_bursts, 2)
                           if self.incoming_bursts >= 5 else None),
        }

    def describe(self) -> dict:
        return dict(self.stats(), scope=self.scope)

    def card(self, baseline: "Style | None" = None) -> dict:
        """This chat's habits, plus phrases distinctively used with this person."""
        card = dict(self.stats(), scope=self.scope)
        nin = sum("您" in t for t in self.own)
        ni = sum("你" in t and "您" not in t for t in self.own)
        if nin + ni >= 2:
            # How the owner addresses this person: a strong personal marker (您 even with peers).
            card["address"] = "您" if nin >= ni else "你"
        if baseline is not None and baseline is not self and len(self.own) >= 8:
            here, everywhere = _phrases(self.own), _phrases(baseline.own)
            total_here, total_all = max(1, len(self.own)), max(1, len(baseline.own))
            scored = []
            for gram, count in here.items():
                if count < 3:
                    continue
                ratio = (count / total_here) / ((everywhere.get(gram, 0) + 1) / total_all)
                if ratio > 1.5:
                    scored.append((count * log(ratio), gram))
            picked: list[str] = []
            for _, gram in sorted(scored, reverse=True):
                if not any(gram in p or p in gram for p in picked):
                    picked.append(gram)
                if len(picked) == 6:
                    break
            card["distinctive_phrases"] = picked
        if baseline is not None:
            card["frequent_phrases"] = [g for g, c in _phrases(self.own or baseline.own).most_common(40)
                                        if c >= 3 and len(g) >= 2][:8]
        return card

    # -- retrieval --------------------------------------------------------
    def examples(self, text: str, count: int, chat: tuple[str, str] | None = None) -> list[dict]:
        query = grams(text)
        if not count or not query or not self.pairs:
            return []
        documents = [grams(p.incoming + " " + p.context) for p in self.pairs]
        df = Counter(term for doc in documents for term in doc)
        average = max(1, sum(doc.total() for doc in documents) / len(documents))
        ranked = []
        for i, (pair, doc) in enumerate(zip(self.pairs, documents)):
            length_penalty = 1.2 * (0.25 + 0.75 * doc.total() / average)
            score = sum(log1p((len(documents) - df[t] + 0.5) / (df[t] + 0.5)) *
                        doc[t] * 2.2 / (doc[t] + length_penalty) for t in query.keys() & doc.keys())
            if not score:
                continue
            same = chat is None or pair.chat == chat
            ranked.append((score * (1.6 if same else 1.0), i, pair, same))
        ranked.sort(key=lambda r: (r[0], r[1]), reverse=True)
        return [{"incoming": p.incoming[:240] if same else "",
                 "context": p.context[:160] if same else "",
                 "owner": [s[:200] for s in p.reply[:4]],
                 "chat": "this_chat" if same else "other_chat"}
                for _, _, p, same in ranked[:max(0, count)]]


GENERIC_REACTIONS = {"嗯", "哦", "好", "好好", "好好好", "好的", "确实", "是这样", "合理", "合理的",
                     "笑死", "没绷住", "太好笑了", "哈哈", "草", "ok", "行", "6", "？", "（"}


def blend(contact: Style, baseline: Style, min_samples: int = MIN_CONTACT_SAMPLES,
          borrow_examples: bool = True) -> Style:
    """Style the runtime uses for one chat.

    Text habits and rhythm come from this chat when it has enough of the owner's
    own messages, otherwise from the owner's overall habits. Examples come from
    this chat first. Replies the owner sent to *other* people are borrowed only
    while this chat has few pairs, and only short ones, so the prompt does not
    carry another person's private details into this conversation.
    """
    if len(contact.own) >= min_samples:
        chosen = contact
        scope = "contact"
    elif contact.own:
        chosen, scope = baseline, "blended"
    else:
        chosen, scope = baseline, "global"
    chats = {p.chat for p in contact.pairs}
    pairs = list(contact.pairs)
    if borrow_examples and len(contact.pairs) < 8:
        pairs += [p for p in baseline.pairs
                  if p.chat not in chats and all(r.casefold() in GENERIC_REACTIONS for r in p.reply)]

    def pick(here: list, there: list, minimum: int = 5) -> list:
        return here if len(here) >= minimum else there

    return Style(
        own=chosen.own if scope == "contact" else (contact.own + baseline.own),
        latencies=pick(contact.latencies, baseline.latencies),
        active_latencies=pick(contact.active_latencies, baseline.active_latencies),
        speeds=pick(contact.speeds, baseline.speeds, 3),
        sizes=pick(contact.sizes, baseline.sizes),
        pairs=pairs,
        scope=scope,
        contact_samples=len(contact.own),
        incoming_bursts=contact.incoming_bursts if contact.incoming_bursts >= 8 else baseline.incoming_bursts,
        replied_bursts=contact.replied_bursts if contact.incoming_bursts >= 8 else baseline.replied_bursts,
    )
