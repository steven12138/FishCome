"""The fine-tuned model ("gem"): trained on the owner's own WeChat history (docs/FINETUNE.md §6).

One model, three uses, trained together:

* instinct — given the chat, what the owner would say next (the first `[+Δ]` is how soon), or
  `[不回]` when the owner would let it pass. Shown to the planner at the start of a turn;
* translate — the same, with `（要说的意思：…）` at the end: the planner's / writer's meaning said
  the way the owner says things (bubbles, gaps, stickers);
* the planner still decides; with `instinct: true` on reply it sends the instinct as is.

The first half of this file is the sample format, shared with the training export
(data/finetune/export.py imports it): whatever the model saw in training, Twin builds here from
the Store the same way. Change it = re-export and retrain.
"""

from __future__ import annotations

import asyncio
import bisect
import datetime as dt
import hashlib
import json
import logging
import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..llm.usage import clip as clip_text

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# The sample format (shared with the export; change both = retrain)

TURN_MERGE = 600          # same side, closer than this: one turn
SESSION_GAP = 7200        # silence that starts a new session
WINDOW = 24               # turns in one block of a session
CONTEXT = 8               # turns before the block, as plain history
OMIT = 20                 # an incoming turn keeps its last OMIT lines
MAX_IMAGES = 4            # others' latest pictures / stickers / video stills shown as images
EARLIER = 30              # messages from before, as a text list in the system block
EARLIER_DAYS = 14
EARLIER_CHARS = 60
BUSY_WINDOW = 3600        # "what I've been doing elsewhere" looks back this far
WEEK = "一二三四五六日"
OPENER = "（对方没说话，你主动开口）"
SKIP = "[不回]"
THINK_MARKERS = ("<|channel>", "<|think|>")     # the base model's thinking tokens; never wanted here
# What the model may write at all, enforced while it decodes: "[不回]", or lines "[+Δ] …" where Δ is
# seconds or minutes (a reply now, not hours later) and a line is a sticker or the owner's own words
# (never a forwarded record, a picture, a quote block or a bare bracket — those come from the chat
# it was shown, not from what one can type).
GRAMMAR = r"""
root ::= "[不回]" | line ("\n" line)*
line ::= "[+" [0-9] [0-9]? [sm] "] " body
body ::= "[表情:" [^\]\n]+ "]" | [^\[「\n ] [^\n]*
"""
CHECK_TRANSLATE = """You review one WeChat message before it is sent. The person ("我") meant to say MEANING; a model rewrote it in that person's own texting style, as a few short lines. Decide whether the rewrite can be sent as is.

Rewriting normally changes things, and that is fine: 你 vs 您, particles, slang, dropped politeness or filler, lines split or merged, different wording, an added sticker.
It fails only if: the meaning changed or flipped; something that matters was lost (the question being asked, a fact, a name, a number, a link); a fact that is not in MEANING was added; unrelated text, a chat log, or garbage got in. When unsure, it passes."""
CHECK_INSTINCT = """You review a reply before it is sent in a WeChat chat. Below are the last messages of the chat and the lines "我" is about to send. Short, casual, joking, perfunctory, or sticker-only replies are all fine, and so is not answering a question fully.

It fails if any of these hold:
- it does not follow what was last being talked about: it answers something else, talks past it, or is garbled or cut off mid-thought;
- it asserts something the chat gives no basis for: a computed result or number, a technical or factual claim, a time, place, plan, or something "I" did or know;
- it contradicts what was just said;
- a chat log, quote block, or garbage got in."""
SYSTEM_V1 = ("这是微信{kind}「{title}」，现在是 {when}。你是这段聊天里的“我”，用我平时的说话方式回复。"
             "每行是一条单独发出的消息，行首 [+4s] 是离上一条消息过了多久。")
SYSTEM = ("这是微信{kind}「{title}」，现在是 {when}。你是这段聊天里的“我”，用我平时的说话方式回复。"
          "每行是一条单独发出的消息，行首 [+4s] 是离上一条消息过了多久。"
          "我这时候不会接话就只写 [不回]；最后有（要说的意思：…）时，把这个意思用我的说法说出来。")
TAG = re.compile(r"^\[\+(\d+)([smhd])\]\s?")
STICKER = re.compile(r"^\[表情[:：]([^\]]+)\]$")
MEDIA_LINE = re.compile(r"^\[(图片|视频|语音|通话|表情)(?:[:：][^\]]*)?\]$")
UNIT = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def ago(seconds: float) -> str:
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h"
    return f"{s // 86400}d"


def stamp(ts: float) -> str:
    t = dt.datetime.fromtimestamp(ts)
    return f"{t:%Y-%m-%d %H:%M} 星期{WEEK[t.weekday()]}"


def silence(seconds: float) -> str:
    """Between two of the owner's turns with nothing from the other side."""
    return f"（过了{ago(seconds)}，对方没回）"


def omitted(n: int) -> str:
    return f"（前面省略{n}条）"


def note(meaning: str) -> str:
    return f"（要说的意思：{' '.join(meaning.split())}）"


def clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n] + "…"


def bubble(text: str, *, me: bool, group: bool, sender: str = "", quote: str = "") -> str:
    """One message as a line body (without its [+Δ] tag)."""
    text = clip(" ".join(text.split("\n")).strip(), 1000 if me else 400)
    if quote:
        quote = re.sub(r"^\s*:\s*", "", " ".join(quote.split()))      # no display name
        text = f"「引用 {clip(quote, 60)}」{text}"
    if group and not me:
        text = f"{sender}：{text}"
    return text


def tagged(line: str, gap: float | None) -> str:
    return line if gap is None else f"[+{ago(gap)}] {line}"


def picks_meaning(turn_key: str) -> bool:
    """Which owner turns are trained with their meaning (translate) and which without (instinct)."""
    return int(hashlib.md5(turn_key.encode()).hexdigest(), 16) % 100 < 60


def turn_key(chat: str, ts: float) -> str:
    return f"{chat}|{int(ts)}"


@dataclass
class Line:
    """One message, the same for the export and for Twin."""
    ts: float
    me: bool
    body: str              # bubble() output
    image: Any = None      # something image_part() can show, when it is someone else's picture


@dataclass
class Turn:
    side: str              # "me" / "other"
    idx: list


def turns_of(lines: list[Line]) -> list[Turn]:
    turns: list[Turn] = []
    for i, m in enumerate(lines):
        side = "me" if m.me else "other"
        if turns and turns[-1].side == side and m.ts - lines[turns[-1].idx[-1]].ts < TURN_MERGE:
            turns[-1].idx.append(i)
        else:
            turns.append(Turn(side, [i]))
    return turns


def session_start(lines, turns, t: int) -> int:
    while t > 0 and lines[turns[t].idx[0]].ts - lines[turns[t - 1].idx[-1]].ts <= SESSION_GAP:
        t -= 1
    return t


def block(lines, turns, last: int) -> tuple[list[int], list[int]]:
    """(context turns, block turns) for a moment whose latest turn is `last`: the WINDOW-turn
    block of the session it falls in (blocks counted from the session's start), and CONTEXT
    turns before that block, never opening on one of mine."""
    session = session_start(lines, turns, last)
    start = session + (last - session) // WINDOW * WINDOW
    ctx = list(range(max(0, start - CONTEXT), start))
    while ctx and turns[ctx[0]].side == "me":
        ctx = ctx[1:]
    return ctx, list(range(start, last + 1))


def relation(lines: list[Line], before: float) -> str:
    """How well I know this chat, from what came before `before` only."""
    past = [m for m in lines if m.ts < before]
    if not past:
        return "关系：第一次在这里说话。"
    recent = [m for m in past if before - m.ts < 30 * 86400]
    mine = sum(m.me for m in recent)
    return (f"关系：从{ago(before - past[0].ts)}前开始有记录，最近30天来回{len(recent)}条（我发了{mine}条），"
            f"上次说话是{ago(before - past[-1].ts)}前。")


def busy(elsewhere: list[tuple[str, int]]) -> str:
    """How much I've said in other chats in the last hour: names and counts, never content."""
    if not elsewhere:
        return "这一小时我没在别的聊天说话。"
    rows = sorted(elsewhere, key=lambda x: -x[1])[:5]
    return "这一小时我在别处：" + "、".join(f"「{clip(t, 16)}」{n}条" for t, n in rows) + "。"


def earlier(lines: list[Line], upto: int, group: bool) -> list[str]:
    """This chat before the shown part, as a short dated text list."""
    if upto <= 0:
        return []
    end = lines[upto].ts if upto < len(lines) else time.time()
    rows = []
    for m in lines[max(0, upto - EARLIER):upto]:
        if end - m.ts > EARLIER_DAYS * 86400:
            continue
        who = "我：" if m.me else ("" if group else "对方：")
        rows.append(f"{dt.datetime.fromtimestamp(m.ts):%m-%d %H:%M} {who}{clip(m.body, EARLIER_CHARS)}")
    return rows


def system(group: bool, title: str, ts: float, rel: str = "", activity: str = "",
           before: list[str] | None = None, version: str = "v2") -> str:
    if version == "v1":      # the first model: one line, no relation / activity / earlier
        return SYSTEM_V1.format(kind="群聊" if group else "私聊", title=title, when=stamp(ts))
    text = SYSTEM.format(kind="群聊" if group else "私聊", title=title, when=stamp(ts))
    extra = [x for x in (rel, activity) if x]
    if before:
        extra.append("更早聊过的：\n" + "\n".join(before))
    return text + ("\n" + "\n".join(extra) if extra else "")


def pick_images(lines, turns, seq, usable: Callable[[Any], bool]) -> set[int]:
    picked: set[int] = set()
    for t in reversed(seq):
        if turns[t].side != "other":
            continue
        for i in reversed(turns[t].idx):
            if len(picked) >= MAX_IMAGES:
                return picked
            if lines[i].image is not None and usable(lines[i].image):
                picked.add(i)
    return picked


def _text(msg: dict, text: str):
    msg["content"].append({"type": "text", "text": text})


def conversation(lines, turns, seq, *, picked=frozenset(), image_part=None,
                 meanings: dict[int, str] | None = None, context=()) -> list[dict]:
    """Turns `seq` as alternating user/assistant messages (content as parts). `meanings` puts a
    note before the owner turns it names; owner turns in `context` get weight 0 (not trained)."""
    first = turns[seq[0]].idx[0]
    out: list[dict] = []
    if turns[seq[0]].side == "me":
        out.append({"role": "user", "content": [{"type": "text", "text": OPENER}]})
    for t in seq:
        turn = turns[t]
        role = "assistant" if turn.side == "me" else "user"
        if out and out[-1]["role"] == role == "assistant":     # I wrote again after a silence
            gap = lines[turn.idx[0]].ts - lines[turns[t - 1].idx[-1]].ts
            out.append({"role": "user", "content": [{"type": "text", "text": silence(gap)}]})
        if role == "assistant" and meanings and t in meanings:
            _text(out[-1], "\n" + note(meanings[t]))
        idx = turn.idx
        parts: list[dict] = []
        buf: list[str] = []
        if role == "user" and len(idx) > OMIT:
            buf.append(omitted(len(idx) - OMIT))
            idx = idx[-OMIT:]
        for i in idx:
            buf.append(tagged(lines[i].body, lines[i].ts - lines[i - 1].ts if i > first else None))
            if i in picked and image_part is not None:
                block_ = image_part(lines[i].image)
                if block_ is None:
                    continue
                parts.append({"type": "text", "text": ("\n" if parts else "") + "\n".join(buf)})
                parts.append(block_)
                buf = []
        if buf:
            parts.append({"type": "text", "text": ("\n" if parts else "") + "\n".join(buf)})
        if out and out[-1]["role"] == role:     # two incoming turns in a row, or after the opener note
            if parts[0]["type"] == "text":
                parts[0] = {"type": "text", "text": "\n" + parts[0]["text"]}
            else:
                parts.insert(0, {"type": "text", "text": "\n"})
            out[-1]["content"] += parts
            continue
        msg = {"role": role, "content": parts}
        if role == "assistant" and t in context:
            msg["weight"] = 0
        out.append(msg)
    return out


def flatten(messages: list[dict]) -> list[dict]:
    """Plain-string content where there is no picture (same template output, smaller request)."""
    out = []
    for m in messages:
        c = m["content"]
        if isinstance(c, list) and all(p.get("type") == "text" for p in c):
            m = {**m, "content": "".join(p["text"] for p in c)}
        out.append(m)
    return out


def parse(raw: str) -> list[tuple[float | None, str]]:
    """The model's output as (gap in seconds or None, line) pairs, tags removed."""
    out = []
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line:
            continue
        gap = None
        if m := TAG.match(line):
            gap = int(m.group(1)) * UNIT[m.group(2)]
            line = line[m.end():].strip()
        if line:
            out.append((gap, line))
    return out


# ---------------------------------------------------------------------------
# Store messages -> Lines

SKIP_KINDS = {"system", "pat", "notification"}
IMAGE_KINDS = {"image", "sticker", "video"}


def _md5(path: str) -> str:
    return Path(path).stem.split("_")[0].lower() if path else ""


def _body(m, names: dict[str, str]) -> str:
    """A Twin Message in the export's words (what the model saw in training)."""
    kind, text = m.kind, (m.text or "").strip()
    if kind == "image":
        text = "[图片]"
    elif kind == "video":
        text = "[视频]"
    elif kind == "sticker":
        name = names.get(_md5(m.media)) if m.media else None
        text = f"[表情:{name}]" if name else "[表情]"
    elif kind == "voice":
        text = f"[语音] {text}".strip() if text and not text.startswith("[") else "[语音]"
    elif kind == "call":
        text = "[通话]"
    elif kind == "record":
        text = text.split("\n", 1)[0]
    return bubble(text, me=m.outgoing, group=m.is_group, sender=m.sender_name or "群友", quote=m.quote)


def lines_of(history, names: dict[str, str], media_root: Path | None) -> list[Line]:
    out = []
    for m in sorted(history, key=lambda m: m.ts):
        if m.kind in SKIP_KINDS or not ((m.text or "").strip() or m.media or m.kind in IMAGE_KINDS):
            continue
        image = None
        if not m.outgoing and m.kind in IMAGE_KINDS and m.media:
            try:
                path = Path(m.media).resolve(strict=True)
                if media_root is None or path.parent == media_root:
                    image = path
            except OSError:
                pass
        out.append(Line(m.ts, bool(m.outgoing), _body(m, names), image))
    return out


def prompt(lines: list[Line], title: str, group: bool, now: float, *, elsewhere=lambda ts: [],
           meaning: str = "", image_part=None, version: str = "v2") -> tuple[list[dict], int]:
    """The request for the owner's next turn, built the way the export builds a sample.
    elsewhere(ts): [(chat title, my messages)] in other chats in the hour before ts.
    version "v1": the first model's format (no system extras, no meaning)."""
    if version == "v1":
        meaning = ""
    turns = turns_of(lines)
    if not turns:
        msgs = [{"role": "system", "content": system(group, title, now, relation(lines, now), busy(elsewhere(now)),
                                                     version=version)},
                {"role": "user", "content": OPENER + ("\n" + note(meaning) if meaning else "")}]
        return msgs, 0
    ctx, blk = block(lines, turns, len(turns) - 1)
    seq = ctx + blk
    start_ts = lines[turns[blk[0]].idx[0]].ts
    picked = pick_images(lines, turns, seq, lambda p: True) if image_part else set()
    # everything in the system block is as of the block's start: stable for WINDOW turns (prompt cache)
    head = system(group, title, start_ts, relation(lines, start_ts), busy(elsewhere(start_ts)),
                  earlier(lines, turns[seq[0]].idx[0], group), version=version)
    msgs = [{"role": "system", "content": [{"type": "text", "text": head}]}]
    msgs += conversation(lines, turns, seq, picked=picked, image_part=image_part)
    if msgs[-1]["role"] == "assistant":
        msgs.append({"role": "user", "content": [{"type": "text", "text": silence(now - lines[-1].ts)}]})
    if meaning:
        _text(msgs[-1], "\n" + note(meaning))
    shown = sum(1 for m in msgs for p in m["content"] if isinstance(p, dict) and p.get("type") != "text")
    return flatten(msgs), shown


# ---------------------------------------------------------------------------
# The mouth, and its server

def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


class Gem:
    def __init__(self, loop):
        self.loop = loop
        self.cfg = loop.cfg
        self._health = (0.0, False)
        self._names: tuple[float, dict[str, str], dict[str, Path]] = (0.0, {}, {})
        self._started = 0.0
        self._banned: list[list] | None = None     # token ids of the thinking markers, per server start
        self.instincts: dict[tuple, tuple[float, list[str], dict]] = {}

    @property
    def opts(self):
        return self.cfg.gem

    # -- paths ------------------------------------------------------------
    def path(self, value: str) -> Path | None:
        """A configured file: absolute, or relative to the profile, or to the repository."""
        if not value:
            return None
        p = Path(value).expanduser()
        if p.is_absolute():
            return p
        for base in (self.cfg.root, _repo_root()):
            if (base / p).exists():
                return base / p
        return self.cfg.root / p

    def stickers(self) -> tuple[dict[str, str], dict[str, Path]]:
        """md5 -> name (for reading), name -> file (for sending), from stickers.json."""
        file = self.path(self.opts.stickers)
        try:
            mtime = file.stat().st_mtime if file else 0.0
        except OSError:
            mtime = 0.0
        if mtime and mtime == self._names[0]:
            return self._names[1], self._names[2]
        names, files = {}, {}
        if mtime:
            try:
                for e in json.loads(file.read_text()):
                    if e.get("uses", 0) >= 3 and e.get("name"):
                        names[e["md5"]] = e["name"]
                        if e.get("file") and (f := file.parent / e["file"]).is_file():
                            files[e["name"]] = f
            except (OSError, ValueError, KeyError) as error:
                log.warning("gem stickers.json unreadable: %s", error)
        self._names = (mtime, names, files)
        return names, files

    # -- server -----------------------------------------------------------
    def _pidfile(self) -> Path:
        run = self.cfg.data_dir / "run"
        run.mkdir(parents=True, exist_ok=True)
        return run / "gem.pid"

    def _running_pid(self) -> int | None:
        try:
            pid = int(self._pidfile().read_text().split()[0])
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
        except (OSError, ValueError, IndexError):
            return None
        return pid if b"-server" in cmdline and b"--alias\0gem" in cmdline else None

    def command(self) -> list[str] | None:
        o = self.opts
        model, mmproj = self.path(o.model_file), self.path(o.mmproj_file)
        if not model or not model.is_file():
            return None
        binary = self.path(o.server_bin) if "/" in o.server_bin else None
        exe = str(binary) if binary and binary.is_file() else o.server_bin or "llama-server"
        port = (re.search(r":(\d+)", o.base_url) or [None, "8780"])[1]
        cmd = [exe, "-m", str(model), "--host", "127.0.0.1", "--port", str(port), "--alias", "gem",
               "-ngl", "99", "-fa", "on", "-ctk", "q8_0", "-ctv", "q8_0", "-c", str(int(o.context)),
               "-np", "1", "-t", str(int(o.threads)), "--poll", "0", "--no-webui",
               "--cache-reuse", "256", "--cache-ram", str(int(o.cache_ram_mb)),
               "--image-max-tokens", "280"]
        if mmproj and mmproj.is_file():
            cmd += ["--mmproj", str(mmproj)]
        if o.idle_unload_minutes > 0:
            cmd += ["--sleep-idle-seconds", str(int(o.idle_unload_minutes * 60))]
        return cmd

    def sync(self) -> str:
        """Bring the local server in line with the setting: on and a model file → running; off → stopped.
        Called at start and whenever the console saves a gem.* setting. Returns what it did."""
        pid = self._running_pid()
        if not self.opts.enabled:
            if pid:
                self.stop(pid)
                return "stopped"
            return "off"
        cmd = self.command()
        if cmd is None:
            return "no model file (base_url only)"
        if pid:
            try:
                same = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")[:-1] == [c.encode() for c in cmd]
            except OSError:
                same = False
            if same:
                return "running"
            self.stop(pid)            # model or options changed
        logs = self.cfg.data_dir / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        with open(logs / "gem.log", "ab") as out:
            # its shared libraries sit next to it (the build directory may have been moved / renamed)
            env = {**os.environ, "LD_LIBRARY_PATH": os.pathsep.join(
                filter(None, (str(Path(cmd[0]).parent), os.environ.get("LD_LIBRARY_PATH", ""))))}
            proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    start_new_session=True, cwd=str(self.cfg.data_dir), env=env)
        self._pidfile().write_text(f"{proc.pid}\n")
        self._started = time.time()
        self._health = (0.0, False)
        self._banned = None
        log.info("gem server starting: pid %s", proc.pid)
        return "started"

    def stop(self, pid: int | None = None):
        pid = pid or self._running_pid()
        if not pid:
            return
        try:
            os.kill(pid, signal.SIGTERM)
            for _ in range(50):
                time.sleep(0.1)
                os.kill(pid, 0)
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self._pidfile().unlink(missing_ok=True)
        self._health = (0.0, False)
        self._banned = None
        log.info("gem server stopped")

    async def status(self) -> dict:
        """What the console shows: switch, version, files, process, health, log tail."""
        o = self.opts

        def file(value):
            p = self.path(value)
            return {"value": value, "path": str(p) if p else "", "exists": bool(p and p.is_file()),
                    "mb": round(p.stat().st_size / 2**20) if p and p.is_file() else 0}

        found = []
        root = _repo_root()
        for base in dict.fromkeys((self.cfg.root / "data" / "gem", root / "data" / "gem")):
            if not base.is_dir():
                continue
            show = lambda p: str(p.relative_to(root)) if p.is_relative_to(root) else str(p)
            projectors = sorted(base.glob("mmproj*.gguf"))
            for g in sorted(base.glob("*.gguf")):
                if g not in projectors:
                    found.append({"value": show(g), "mb": round(g.stat().st_size / 2**20),
                                  "mmproj": show(projectors[0]) if projectors else ""})
        names, files = self.stickers()
        log_file = self.cfg.data_dir / "logs" / "gem.log"
        tail = []
        if log_file.exists():
            with open(log_file, "rb") as f:
                f.seek(max(0, log_file.stat().st_size - 6000))
                tail = [x for x in f.read().decode("utf-8", "replace").splitlines()[1:] if x.strip()][-12:]
        pid = self._running_pid()
        return {"enabled": o.enabled, "version": o.version, "base_url": o.base_url,
                "model": file(o.model_file), "mmproj": file(o.mmproj_file), "found": found,
                "stickers": {"named": len(names), "files": len(files)},
                "pid": pid, "ready": await self.ready() if (pid or not self.command()) and o.enabled else False,
                "managed": self.command() is not None, "started": self._started, "log": tail}

    async def ready(self) -> bool:
        checked, ok = self._health
        if time.time() - checked < (5 if ok else 3):
            return ok
        import httpx
        url = self.opts.base_url.rstrip("/").removesuffix("/v1") + "/health"
        try:
            async with httpx.AsyncClient(timeout=2.0) as http:
                r = await http.get(url)
            ok = r.status_code == 200
        except httpx.HTTPError:
            ok = False
        self._health = (time.time(), ok)
        return ok

    # -- writing ----------------------------------------------------------
    @property
    def v1(self) -> bool:
        return self.opts.version == "v1"

    async def banned(self, http) -> list[list]:
        """[[id, false], …] for the base model's thinking markers. The fine-tune never saw them, but
        on an unusual chat the base habit can still open a thought channel and spend the whole
        answer there (an empty reply). Ids come from the running server's own vocabulary."""
        if self._banned is None:
            import httpx
            root = self.opts.base_url.rstrip("/").removesuffix("/v1")
            ids = set()
            for marker in THINK_MARKERS:
                try:
                    r = await http.post(root + "/tokenize", json={"content": marker, "parse_special": True})
                    toks = r.json().get("tokens") or []
                except (httpx.HTTPError, ValueError):
                    return []                    # try again next time
                if len(toks) == 1:               # only a marker that is one special token
                    ids.add(toks[0] if isinstance(toks[0], int) else toks[0].get("id"))
            self._banned = [[i, False] for i in sorted(ids)]
        return self._banned

    async def route(self, key, planner_words: str = "", speech: dict | None = None) -> str:
        """"" when the model may speak in this chat now, else why not."""
        if not self.opts.enabled:
            return "off"
        if key[0] != "wechat":
            return "not a WeChat chat"
        if self.loop.cat_mode(key):
            return "cat mode"          # the cat voice is the general writer's
        if "```" in planner_words or re.search(r"https?://", planner_words):
            return "code or a link to send verbatim"
        if self.v1 and speech is not None:
            # The first model only continues the chat: anything it would have to be told stays
            # with the writer.
            if planner_words:
                return "v1: exact content to include"
            if speech.get("news") or speech.get("errand") or speech.get("opener"):
                return "v1: carries material it hasn't seen"
            if speech.get("dialogue_act") in ("answer", "partial_answer") and (
                    self.loop.looked_up or getattr(self.loop, "read_pages", {}).get(key)):
                return "v1: passes on what was just looked up"
        if not await self.ready():
            return "server not ready"
        return ""

    def _elsewhere(self, key, ts: float) -> list[tuple[str, int]]:
        rows = self.loop.store.db.execute(
            "SELECT chat, max(json_extract(payload,'$.chat_title')), count(*) FROM messages "
            "WHERE channel=? AND chat<>? AND ts>=? AND ts<? AND json_extract(payload,'$.outgoing') "
            "GROUP BY chat", (key[0], key[1], ts - BUSY_WINDOW, ts)).fetchall()
        return [(title or chat, n) for chat, title, n in rows]

    async def write(self, key, meaning: str = "") -> tuple[list[str], dict, dict]:
        """(lines to send, plan for speak: gaps + stickers, trace). Without a meaning this is the
        owner's instinct (possibly [不回] → no lines); with one, the meaning said the owner's way."""
        import httpx
        from ..vision import image_block
        history = self.loop.store.recent(key, 300)
        title = next((m.chat_title for m in reversed(history) if m.chat_title), "") or self.loop.tools._title(key)
        names, files = self.stickers()
        lines_ = lines_of(history, names, (self.cfg.data_dir / "media").resolve())

        def picture(path):
            try:
                return image_block(Path(path))
            except (OSError, ValueError):
                return None

        messages, shown = prompt(lines_, title, key[1].endswith("@chatroom"), time.time(),
                                 elsewhere=lambda ts: self._elsewhere(key, ts), meaning=meaning,
                                 image_part=picture, version=self.opts.version)
        body = {"model": "gem", "messages": messages, "max_tokens": int(self.opts.max_tokens),
                "temperature": float(self.opts.temperature), "top_p": float(self.opts.top_p),
                "cache_prompt": True, "grammar": GRAMMAR}
        visible = [{"role": m["role"], "content": m["content"] if isinstance(m["content"], str) else
                    "".join(p.get("text", "") if p.get("type") == "text" else "〈图片〉" for p in m["content"])}
                   for m in messages]
        started = time.time()
        tries: list[dict] = []
        async with httpx.AsyncClient(timeout=float(self.opts.timeout)) as http:
            if banned := await self.banned(http):
                body["logit_bias"] = banned
            for _ in range(1 + max(0, int(self.opts.retries))):
                r = await http.post(self.opts.base_url.rstrip("/") + "/chat/completions", json=body)
                r.raise_for_status()
                data = r.json()
                got = self._read(data, files)
                tries.append(got)
                if got["skip"]:
                    got["ok"] = True
                    break
                if not got["lines"]:
                    got["ok"], got["check"] = False, "NO: nothing sendable came out"
                    continue
                got["ok"], got["check"] = await self.check(lines_, meaning, got["lines"])
                if got["ok"] or got["check"].startswith("UNCHECKED"):
                    break          # passed, or the checker is down: another sample wouldn't get checked either
        chosen = tries[-1]
        passed = chosen["ok"]
        lines = chosen["lines"] if passed else []
        trace = {"writer": "gem", "version": self.opts.version,
                 "mode": "v1" if self.v1 else "translate" if meaning else "instinct", "meaning": meaning,
                 "prompt": visible, "images": shown, "raw": chosen["raw"], "skip": chosen["skip"], "lines": lines,
                 "first_gap": chosen["first_gap"], "gaps": chosen["gaps"] if passed else [],
                 "stickers": chosen["stickers"] if passed else {}, "dropped": chosen["dropped"],
                 "check": chosen.get("check", ""), "rejected": [
                     {"raw": t["raw"], "check": t.get("check", "")} for t in tries if not t["ok"]],
                 "seconds": round(time.time() - started, 2), "usage": chosen["usage"]}
        if event := getattr(self.loop, "event", None):          # the console's main-loop timeline
            last_user = next((m["content"] for m in reversed(visible) if m["role"] == "user"), "")
            event("model", {
                "role": "gem", "model": Path(self.opts.model_file).name,
                "purpose": {"v1": "写回复（v1）", "translate": "翻译成主人的说法", "instinct": "第一反应"}[trace["mode"]],
                "seconds": trace["seconds"], "usage": trace["usage"], "images": shown,
                "system": clip_text(visible[0]["content"] if visible else "", 3000), "input": clip_text(last_user, 6000),
                "input_chars": sum(len(m["content"]) for m in visible),
                "output": chosen["raw"], "lines": lines, "skip": chosen["skip"], "check": trace["check"],
                "rejected": trace["rejected"], "tries": len(tries)})
        return lines, {"gaps": trace["gaps"], "stickers": trace["stickers"]}, trace

    @staticmethod
    def _read(data: dict, files: dict[str, Path]) -> dict:
        """One completion as lines Twin can send: gaps, stickers it really has, and what it dropped."""
        raw = data["choices"][0]["message"].get("content") or ""
        lines, gaps, stickers, dropped = [], [], {}, []
        skip = raw.strip().startswith(SKIP) or any(line == SKIP for _, line in parse(raw))
        for gap, line in ([] if skip else parse(raw)):
            if m := STICKER.match(line):
                if m.group(1) in files:
                    stickers[len(lines)] = str(files[m.group(1)])
                    lines.append(line)
                    gaps.append(gap)
                else:
                    dropped.append(line)
                continue
            if MEDIA_LINE.match(line):
                dropped.append(line)          # pictures etc. it "sent": it can't send those
                continue
            lines.append(line)
            gaps.append(gap)
        usage, timings = data.get("usage") or {}, data.get("timings") or {}
        return {"raw": raw, "skip": skip, "lines": lines, "gaps": gaps, "stickers": stickers, "dropped": dropped,
                "first_gap": next((g for g, _ in parse(raw)), None),
                "usage": {"prompt_tokens": usage.get("prompt_tokens"),
                          "completion_tokens": usage.get("completion_tokens"),
                          "cached_tokens": timings.get("cache_n")}}

    async def check(self, lines_: list[Line], meaning: str, said: list[str]) -> tuple[bool, str]:
        """A second opinion before anything goes out: the background model's verdict on whether
        these lines can be sent (a translation: faithful to the meaning; an instinct: follows the chat
        and makes nothing up). Off: passes. On but unanswered (rate limit, timeout, no model): does NOT
        pass — an unchecked line from the fine-tune is exactly what the check is there to stop; the
        caller falls back to the writer's own words (translation) or shows the planner nothing."""
        if not self.opts.check:
            return True, ""
        llm = getattr(self.loop.hub.agent, "llm", None)
        if llm is None:
            return False, "UNCHECKED: no checker model"
        from ..llm.judge import verdict
        from ..llm.usage import doing
        shown = "\n".join(("我：" if l.me else "") + l.body for l in lines_[-12:])
        out = "\n".join(said)
        if meaning:
            rules, text = CHECK_TRANSLATE, f"Recent chat:\n{shown}\n\nMEANING: {meaning}\n\nRewrite:\n{out}"
        else:
            rules, text = CHECK_INSTINCT, f"Recent chat:\n{shown}\n\nAbout to send:\n{out}"
        try:
            with doing("check gem " + ("translation" if meaning else "first reaction")):
                ok, issues = await verdict(llm, rules, text, timeout=float(self.opts.check_timeout))
        except Exception as error:          # a check that didn't run is not a pass; the reply still goes out
            log.warning("gem check unavailable: %s", error)
            return False, f"UNCHECKED: {type(error).__name__}: {str(error)[:120]}"
        return ok, "ok" if ok else f"NO: {issues or 'no reason given'}"

    async def instinct(self, key) -> str:
        """The owner's first reaction, as a note for the planner ("" when the model can't be asked).
        Kept for reply(instinct=true) as long as nothing new comes in."""
        if self.v1 or await self.route(key):
            return ""          # v1 was never trained to let things pass; it only writes
        try:
            lines, plan, trace = await self.write(key)
        except Exception as error:
            log.warning("gem instinct failed: %s", error)
            return ""
        newest = max((m.ts for m in self.loop.store.recent(key, 1)), default=0.0)
        self.instincts[tuple(key)] = (newest, lines, plan)
        self.loop.store.trace(self.loop.turn_id, key, "gem_instinct", trace)
        if trace["skip"]:
            return "【主人的第一反应】这种时候主人一般不接话（只是参考，决定还是你做）。"
        if not lines:
            return ""          # nothing usable came out (e.g. only pictures it can't send): no reaction to show
        when = f"，大概{ago(trace['first_gap'])}后" if trace.get("first_gap") is not None else ""
        return ("【主人的第一反应】" + when + "会这样回（一行一条；只是参考：合适就 reply 时填 instinct=true 原样发，"
                "要说别的照常写意图）：\n" + "\n".join(lines))

    def take_instinct(self, key) -> tuple[list[str], dict] | None:
        """The instinct from this turn, if nothing has come in since it was formed."""
        kept = self.instincts.get(tuple(key))
        if not kept:
            return None
        newest = max((m.ts for m in self.loop.store.recent(key, 1)), default=0.0)
        return (kept[1], kept[2]) if newest <= kept[0] and kept[1] else None
