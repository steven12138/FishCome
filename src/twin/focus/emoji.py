"""Stickers the agent can send: the ones it has received (file + description), picked by
emotion / content like MaiBot's emoji system does.  Sent as pictures for now."""

from __future__ import annotations

import json
import random
from collections import Counter
from pathlib import Path


def _grams(text: str) -> Counter:
    s = "".join(text.split()).casefold()
    return Counter(s[i:i + 2] for i in range(len(s) - 1)) + Counter(s)


def sendable(path: Path) -> Path | None:
    """The sticker as it came if we kept it; otherwise the still only if it is one frame
    (the recognition copy of an animated sticker is a strip of frames side by side)."""
    md5 = path.stem.removesuffix("_w")
    for ext in (".gif", ".png", ".webp", ".jpg"):
        original = path.with_name(f"{md5}_orig{ext}")
        if original.is_file():
            return original
    try:
        from PIL import Image
        with Image.open(path) as image:
            width, height = image.size
        return path if width <= 2.2 * height else None
    except (OSError, ValueError):
        return None


def library(store, media_dir: Path, limit: int = 400) -> list[tuple[str, str]]:
    """(sendable path, description) of received stickers that are on disk, newest first, one per file."""
    rows = store.db.execute(
        "SELECT payload FROM messages WHERE json_extract(payload,'$.kind')='sticker' "
        "AND json_extract(payload,'$.media')!='' ORDER BY ts DESC LIMIT ?", (limit * 3,)).fetchall()
    seen, out = set(), []
    for (payload,) in rows:
        data = json.loads(payload)
        path = Path(data.get("media") or "")
        if path.name in seen or path.parent != media_dir or not path.is_file() or not data.get("text"):
            continue
        seen.add(path.name)
        send = sendable(path)
        if send is None:
            continue
        out.append((str(send), data["text"]))
        if len(out) >= limit:
            break
    return out


def pick(store, media_dir: Path, wanted: str) -> tuple[str, str] | None:
    """Best match for the wanted emotion/scene; a little randomness among close matches."""
    want = _grams(wanted)
    scored = []
    for path, description in library(store, media_dir):
        score = sum((want & _grams(description)).values())
        if score >= 2:
            scored.append((score, path, description))
    if not scored:
        return None
    scored.sort(reverse=True)
    top = [s for s in scored if s[0] >= scored[0][0] * 0.8][:5]
    _, path, description = random.choice(top)
    return path, description
