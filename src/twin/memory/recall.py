"""Retrieve dated evidence outside the recent window of this conversation."""

import json
from collections import Counter
from math import log1p

from ..events import Message
from .style import grams


def recall(store, key, query, before, limit=2):
    # Bound long pasted queries and the number of candidate messages brought
    # into Python. The indexed chat/time predicate covers the full archive.
    terms = list(grams(query.casefold()))[:32]
    if not terms or not any(any(c.isalnum() for c in t) for t in terms):
        return []
    matches = " OR ".join("instr(lower(json_extract(payload,'$.text')),?)" for _ in terms)
    sql = f"""SELECT payload FROM messages WHERE channel=? AND chat=? AND ts<?
              AND json_extract(payload,'$.kind')='text' AND NOT json_extract(payload,'$.by_agent')
              AND ({matches}) ORDER BY ts DESC,rowid DESC LIMIT 160"""
    candidates = []
    frequency = Counter()
    for (payload,) in store.db.execute(sql, (*key, before, *terms)):
        msg = Message(**json.loads(payload))
        common = set(terms).intersection(grams(msg.text))
        exact = query.strip().casefold()
        if len(common) >= 2 or msg.text.casefold() == exact or exact in common:
            candidates.append((msg, common))
            frequency.update(common)
    ranked = sorted(candidates, reverse=True, key=lambda item: (
        sum(log1p(len(candidates) / frequency[t]) for t in item[1]), item[0].ts))
    selected = {}
    for msg, _ in ranked[:limit]:
        selected[msg.msg_id] = msg
        row = store.db.execute(
            "SELECT payload FROM messages WHERE channel=? AND chat=? AND ts>? AND ts<? "
            "ORDER BY ts,rowid LIMIT 1", (*key, msg.ts, min(before, msg.ts + 600))).fetchone()
        if row:
            reply = Message(**json.loads(row[0]))
            if reply.outgoing != msg.outgoing and reply.kind == "text" and not reply.by_agent:
                selected[reply.msg_id] = reply
    return sorted(selected.values(), key=lambda m: m.ts)
