"""Native WeChat control for the pinned Linux build (background, GDB based).

The low-level offsets were verified against WeChat 4.1.13.29.  Compared with the
prototype in ~/Documents/ddd/wechat-background this module:

* scans only the GLib heap first (all relevant Qt objects live there), and caches
  the discovered object addresses in ``data/wechat-native.json``;
* reuses the same Qt chat view/editor/button objects across conversation
  switches, validating three vtables and the recipient instead of rescanning
  ~1.3 GB of memory for every operation;
* reads only the tail of the native message model, so polling a long chat does
  not copy every message text on every tick;
* reports the sender of each row (offset +0x130), which lets the channel tell
  the owner's messages from the peer's;
* restores desktop focus if a native selection briefly activates WeChat.

All memory access is read-only.  Sending goes through the client's own Send
button and is confirmed against both the native row and the session database.
"""

from __future__ import annotations

import json
import os
import re
import signal
import struct
import subprocess
import tempfile
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ._client_queue import client_queue, queued
from .errors import NativeError, SnapshotChanged, StaleReply
from .instance import WECHAT_EXE, Instance, starttime, wxkit_home
from .keys import lookup
from .parse import (  # noqa: F401  (re-exported for callers)
    IMAGE_SUFFIXES, OBJECT_CHAR, TYPE_KINDS, NativeMessage, SessionInfo, SessionRow,
    _MD5, _tag, parse_content, parse_record,
)

import logging
log = logging.getLogger(__name__)

BUILD_ID = "893653acb7746a5fc008abacf6aa380b7c26398d"
CHUNK = 8 * 1024 * 1024
MAX_SCAN = 2 * 1024 * 1024 * 1024

# Native offsets.  They are only valid for BUILD_ID above.
SESSION_LIST = 0xA6A7D20
VIEW = 0xA6A2CE8
EDITOR = 0xA6A2810
BUTTON = 0xA8750F0
CHAT_DETAIL = 0xA6A2490
MESSAGE_VIEW = 0xA6A3230
MESSAGE_MODEL = 0xA74C938
TEXT_ROW = 0xA761040
LATE_ROW_WINDOW = 40                # old rows to look past the cursor for late-synced newer ones

SEND_LABELS = (b"S\0e\0n\0d\0", "发送".encode("utf-16-le"))
XBUTTON = 0xA8746B0                 # mmui::XButton: text links (Switch Account …)
LOGIN_LABELS = ("Log In", "登录", "Enter Weixin", "进入微信")   # the remembered-account login window
SWITCH_LABELS = ("Switch Account", "切换账号")
TRANSCRIBE_LABELS = ("Convert to text", "转文字", "转为文字")
QUOTE_LABELS = ("Quote", "引用")
RECYCLER_LIST = 0xA879980          # mmui::RecyclerListView: the message list inside MessageView
MESSAGE_ITEM = 0xA699CC0            # a message row's widget in the chat view; +0x230 -> its native row
FILEHELPER_ALIASES = {"filehelper", "文件传输助手", "file transfer"}
SESSION_LINE = re.compile(r"([0-9A-Fa-f]+)\|(\d+)\|(-?\d+)\|(-?\d+)")
DRAFT_BLOCKED = "NATIVE_ABORT A draft or other sendable content is already present"
DRAFT_SETTLE_DELAYS = (0.15, 0.35)


@dataclass(frozen=True)
class Receipt:
    local_id: int
    timestamp: float
    confirmed: bool
    native: bool
    reports: tuple[str, ...] = ()


@dataclass
class _Widgets:
    view: int
    editor: int
    button: int
    account: str = ""


class NativeMemory:
    """Small typed reader over /proc/<pid>/mem with Qt layout checks."""

    def __init__(self, descriptor: int):
        self.fd = descriptor

    def read(self, address: int, size: int) -> bytes:
        if not 0x10000 <= address < 0x800000000000:
            raise SnapshotChanged("unexpected native object address")
        data = os.pread(self.fd, size, address)
        if len(data) != size:
            raise SnapshotChanged("a native object changed while being read")
        return data

    def u32(self, address: int) -> int:
        return struct.unpack("<I", self.read(address, 4))[0]

    def pointer(self, address: int) -> int:
        return struct.unpack("<Q", self.read(address, 8))[0]

    def private(self, widget: int) -> int:
        private = self.pointer(widget + 8)
        if self.pointer(private + 8) != widget:
            raise SnapshotChanged("unexpected Qt object layout")
        return private

    def children(self, widget: int) -> list[int]:
        data = self.pointer(self.private(widget) + 24)
        _, capacity, start, end = struct.unpack("<4i", self.read(data, 16))
        if not 0 <= start <= end <= capacity or end - start > 2048:
            raise SnapshotChanged("unexpected Qt child list")
        values = self.read(data + 16 + start * 8, (end - start) * 8)
        return [item[0] for item in struct.iter_unpack("<Q", values) if item[0]]

    def string(self, address: int, maximum: int) -> bytes:
        value = self.read(address, 24)
        if value[0] & 1:
            _, size, pointer = struct.unpack("<QQQ", value)
            if size > maximum:
                raise SnapshotChanged("unexpected native text length")
            return self.read(pointer, size) if size else b""
        size = value[0] >> 1
        if size > 22:
            raise SnapshotChanged("unexpected short-string layout")
        return value[1:1 + size]


@contextmanager
def _open_mem(pid: int):
    fd = os.open(f"/proc/{pid}/mem", os.O_RDONLY)
    try:
        yield NativeMemory(fd)
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# Process, maps and focus


def _maps(pid: int) -> list[str]:
    return Path(f"/proc/{pid}/maps").read_text().splitlines()


def _base_address(pid: int) -> int:
    for line in _maps(pid):
        fields = line.split()
        if len(fields) >= 6 and fields[5] == str(WECHAT_EXE) and fields[2] == "00000000":   # may end " (deleted)"
            return int(fields[0].split("-")[0], 16)
    raise NativeError("找不到微信可执行文件的加载地址")


def _build_matches(pid: int) -> bool:
    try:
        notes = subprocess.check_output(["readelf", "-n", f"/proc/{pid}/exe"],
                                        text=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as error:
        raise NativeError("无法读取微信 ELF Build ID") from error
    return BUILD_ID in notes


def _ranges(pid: int) -> tuple[tuple[int, int] | None, list[tuple[int, int]]]:
    heap = None
    anonymous: list[tuple[int, int]] = []
    for line in _maps(pid):
        fields = line.split(maxsplit=5)
        span, perms = fields[:2]
        name = fields[5] if len(fields) == 6 else ""
        if perms != "rw-p" or name not in ("", "[heap]"):
            continue
        start, end = (int(address, 16) for address in span.split("-"))
        if name == "[heap]":
            heap = (start, end)
        else:
            anonymous.append((start, end))
    return heap, anonymous


# ---------------------------------------------------------------------------
# Database access (read-only sqlcipher; keys shared with the notifier cache)


def sqlcipher(database: Path, query: str, timeout: float = 5.0, caches: list[Path] | None = None) -> list[str]:
    key = lookup(database, caches or [])
    statements = f'PRAGMA key="x\'{key}\'";\nPRAGMA query_only=ON;\n{query.rstrip(";")};\n'
    try:
        run = subprocess.run(
            ["sqlcipher", "-batch", "-bail", "-init", "/dev/null", f"{database.resolve().as_uri()}?mode=ro"],
            input=statements, text=True, capture_output=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise NativeError(f"sqlcipher 读取微信数据库失败: {error}") from error
    if run.returncode:
        raise NativeError(f"微信数据库查询失败: {run.stderr.strip()[-200:]}")
    return [line for line in run.stdout.splitlines() if line not in ("", "ok")]


# ---------------------------------------------------------------------------
# Native adapter


def _chatroom_nicknames(buffer: bytes) -> dict[str, str]:
    """chat_room.ext_buffer (protobuf): repeated field 1 = {1: wxid, 2: group nickname, 4: inviter}."""
    def varint(data: bytes, i: int) -> tuple[int, int]:
        value = shift = 0
        while True:
            byte = data[i]
            i += 1
            value |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                return value, i

    def fields(data: bytes):
        i = 0
        while i < len(data):
            key, i = varint(data, i)
            kind = key & 7
            if kind == 0:
                value, i = varint(data, i)
            elif kind == 2:
                size, i = varint(data, i)
                value, i = data[i:i + size], i + size
            elif kind == 5:
                value, i = data[i:i + 4], i + 4
            elif kind == 1:
                value, i = data[i:i + 8], i + 8
            else:
                return
            yield key >> 3, value

    names: dict[str, str] = {}
    try:
        for number, entry in fields(buffer):
            if number != 1 or not isinstance(entry, bytes):
                continue
            member = dict(fields(entry))
            username, nick = member.get(1), member.get(2)
            if isinstance(username, bytes) and isinstance(nick, bytes) and nick:
                names[username.decode("utf-8", "replace")] = nick.decode("utf-8", "replace")
    except (IndexError, UnicodeError):
        pass
    return names


class WeChatNative:
    """Background control of one WeChat client (see :class:`wxkit.instance.Instance`).

    ``owner_active`` is the policy for "the owner is using this client right
    now": the host client pauses while its window has focus; a sandbox belongs
    to the agent completely, so it never pauses (a native selection that
    happens to activate its window still hands focus back).
    """

    def __init__(self, instance: Instance | str | None = None, cache_path: Path | None = None,
                 owner_name: str = "我"):
        if not isinstance(instance, Instance):
            instance = Instance.parse(instance) if instance in (None, "host") or str(instance).startswith("sandbox:") \
                else Instance.host(instance)            # legacy: a host data_root path
        self.instance = instance
        self.cache_path = cache_path
        self.owner_name = owner_name
        self._storage: Path | None = None
        self._pid: int | None = None
        self._start: str = ""
        self._base: int = 0
        self._tables: list[int] = []
        self._widgets: _Widgets | None = None
        self.group_nicks: dict[str, str] = {}
        self._contacts: dict[str, dict[str, str]] = {}
        self._contacts_at = 0.0
        self._verified_accounts: set[str] = set()
        self._lock = threading.RLock()
        self._client_queue = client_queue(wxkit_home() / "locks" / f"{instance.label}.lock")

    # -- account -------------------------------------------------------------
    @property
    def storage(self) -> Path:
        if self._storage is None:
            self._storage = self.instance.storage()
        return self._storage

    @storage.setter
    def storage(self, value: Path):
        self._storage = Path(value)

    @property
    def owner(self) -> str:
        return Instance.owner_of(self.storage)

    def owner_active(self) -> bool:
        return self.instance.is_host and self.instance.focused()

    def _focus(self):
        from .instance import focused_window
        return focused_window()

    # -- process lifecycle -------------------------------------------------
    def ensure_process(self) -> tuple[int, int]:
        with self._lock:
            pid = self.instance.pid()
            start = starttime(pid)
            if pid != self._pid or start != self._start:
                if not _build_matches(pid):
                    raise NativeError(
                        "这个微信版本的 Build ID 未验证；原生偏移只适用于 4.1.13.29"
                    )
                self._pid, self._start = pid, start
                self._base = _base_address(pid)
                self._tables, self._widgets = [], None
                self._storage, self._contacts, self._contacts_at = None, {}, 0.0   # may be another account now
                self._load_cache()
            return pid, self._base

    def _load_cache(self):
        if not self.cache_path or not self.cache_path.exists():
            return
        try:
            data = json.loads(self.cache_path.read_text())
        except (OSError, json.JSONDecodeError):
            return
        if (data.get("pid") != self._pid or data.get("starttime") != self._start
                or data.get("base") != self._base):
            return
        self._tables = [int(v) for v in data.get("tables", [])]
        widgets = data.get("widgets")
        if isinstance(widgets, dict) and {"view", "editor", "button"} <= widgets.keys():
            self._widgets = _Widgets(int(widgets["view"]), int(widgets["editor"]),
                                     int(widgets["button"]), widgets.get("account", ""))

    def _save_cache(self):
        if not self.cache_path or not self._pid:
            return
        payload = {
            "pid": self._pid, "starttime": self._start, "base": self._base,
            "tables": self._tables,
            "widgets": ({"view": self._widgets.view, "editor": self._widgets.editor,
                         "button": self._widgets.button, "account": self._widgets.account}
                        if self._widgets else None),
            "saved_at": time.time(),
        }
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.cache_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload))
        tmp.replace(self.cache_path)

    # -- scanning ----------------------------------------------------------
    def _scan_ranges(self, ranges, patterns: dict[str, bytes]) -> dict[str, set[int]]:
        found: dict[str, set[int]] = {name: set() for name in patterns}
        pid, base = self.ensure_process()
        with open(f"/proc/{pid}/mem", "rb", buffering=0) as mem:
            scanned = 0
            for start, end in ranges:
                previous = b""
                for address in range(start, end, CHUNK):
                    if scanned >= MAX_SCAN:
                        return found
                    try:
                        data = os.pread(mem.fileno(), min(end - address, CHUNK, MAX_SCAN - scanned),
                                        address)
                    except OSError:
                        previous = b""
                        continue
                    scanned += len(data)
                    block = previous + data
                    origin = address - len(previous)
                    for name, needle in patterns.items():
                        index = 0
                        while (index := block.find(needle, index)) >= 0:
                            pointer = origin + index
                            if pointer % 8 == 0 and pointer not in found[name]:
                                found[name].add(pointer)
                            index += 1
                    previous = data[-7:]
        return found

    def _discover(self):
        pid, base = self.ensure_process()
        patterns = {
            "table": struct.pack("<Q", base + SESSION_LIST),
            "view": struct.pack("<Q", base + VIEW),
            "editor": struct.pack("<Q", base + EDITOR),
            "button": struct.pack("<Q", base + BUTTON),
        }
        heap, anonymous = _ranges(pid)
        found = self._scan_ranges([heap] if heap else anonymous, patterns)
        missing = {name: needle for name, needle in patterns.items() if not found[name]}
        if missing and heap:
            extra = self._scan_ranges(anonymous, missing)
            for name, values in extra.items():
                found[name].update(values)
        self._tables = self._valid_tables(found["table"], base, pid)
        self._widgets = None
        try:
            self._widgets = self._pick_widgets(found["view"], found["editor"], found["button"], base, pid)
        finally:
            # Keep the session list even when no conversation is open yet: it is
            # what opens one (fresh WeChat start shows no chat, so no input box).
            self._save_cache()

    @staticmethod
    def _valid_tables(candidates: set[int], base: int, pid: int) -> list[int]:
        tables = []
        with open(f"/proc/{pid}/mem", "rb", buffering=0) as stream:
            mem = NativeMemory(stream.fileno())
            for address in candidates:
                try:
                    if mem.pointer(address) == base + SESSION_LIST:
                        mem.private(address)
                        tables.append(address)
                except (SnapshotChanged, OSError):
                    continue
        if not 1 <= len(tables) <= 12:
            raise NativeError(f"无法定位微信会话列表（候选 {len(tables)} 个）")
        return sorted(tables)

    @staticmethod
    def _descendant(mem: NativeMemory, widget: int, owner: int) -> bool:
        for _ in range(10):
            try:
                private = mem.pointer(widget + 8)
                if mem.pointer(private + 8) != widget:
                    return False
                widget = mem.pointer(private + 16)
            except (SnapshotChanged, OSError):
                return False
            if widget == owner:
                return True
            if not widget:
                return False
        return False

    @staticmethod
    def _send_label(mem: NativeMemory, button: int) -> bool:
        try:
            data = mem.pointer(button + 0x120)
            ref, size, _, _, offset = struct.unpack("<iIIIq", mem.read(data, 24))
            if ref < -1 or size not in (2, 4) or not 0 < offset < 2**31:
                return False
            return mem.read(data + offset, size * 2) in SEND_LABELS
        except (SnapshotChanged, OSError, struct.error):
            return False

    def _pick_widgets(self, views: set[int], editors: set[int], buttons: set[int],
                      base: int, pid: int) -> _Widgets:
        matches: list[_Widgets] = []
        with open(f"/proc/{pid}/mem", "rb", buffering=0) as stream:
            mem = NativeMemory(stream.fileno())
            for view in views:
                try:
                    if mem.pointer(view) != base + VIEW:
                        continue
                    account = mem.string(view + 0x250, 128).decode()
                except (SnapshotChanged, OSError, UnicodeError):
                    continue
                if not account:
                    continue
                found_editors = [e for e in editors if self._descendant(mem, e, view)]
                found_buttons = [b for b in buttons
                                 if self._send_label(mem, b) and self._descendant(mem, b, view)]
                if len(found_editors) == len(found_buttons) == 1:
                    matches.append(_Widgets(view, found_editors[0], found_buttons[0], account))
        if len(matches) != 1:
            raise NativeError(
                f"无法唯一定位微信聊天输入框（视图 {len(views)}，可用组合 {len(matches)}）"
            )
        return matches[0]

    # -- validation --------------------------------------------------------
    def _valid(self, mem: NativeMemory, widgets: _Widgets, chat: str | None,
               base: int) -> bool:
        try:
            if mem.pointer(widgets.view) != base + VIEW:
                return False
            if mem.pointer(widgets.editor) != base + EDITOR:
                return False
            if mem.pointer(widgets.button) != base + BUTTON:
                return False
            if not self._descendant(mem, widgets.editor, widgets.view):
                return False
            if not self._descendant(mem, widgets.button, widgets.view):
                return False
            if not self._send_label(mem, widgets.button):
                return False
            account = mem.string(widgets.view + 0x250, 128).decode()
        except (SnapshotChanged, OSError, UnicodeError):
            return False
        widgets.account = account
        return chat is None or account == chat

    def _select(self, chat: str):
        pid, base = self.ensure_process()
        if not self._tables:
            try:
                self._discover()
            except NativeError:
                if not self._tables:
                    raise
        before = self._focus()
        reports = self._run_gdb(pid, {"base": base, "mode": "select", "recipient": chat,
                                      "tables": self._tables})
        self.instance.restore_focus(before)
        if "NATIVE_SESSION_SELECTION_RETURNED" not in reports:
            raise NativeError(next((r for r in reports if r.startswith("NATIVE_ABORT")),
                                   "微信会话选择失败"))
        time.sleep(0.35)

    @queued
    def ensure_open(self, chat: str) -> _Widgets:
        pid, base = self.ensure_process()
        if not self._widgets:
            try:
                self._discover()
            except NativeError:
                if not self._tables:
                    raise
                # No conversation open (e.g. right after WeChat starts): open this
                # one from the session list, then the input box exists.
                self._select(chat)
                self._discover()
        with _open_mem(pid) as mem:
            if self._valid(mem, self._widgets, chat, base):
                return self._widgets
        self._select(chat)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with _open_mem(pid) as mem:
                if self._valid(mem, self._widgets, chat, base):
                    return self._widgets
            time.sleep(0.1)
        self._widgets = None
        self._discover()
        with _open_mem(pid) as mem:
            if self._valid(mem, self._widgets, chat, base):
                return self._widgets
        raise NativeError(f"微信没有打开会话 {chat}")

    # -- message model -----------------------------------------------------
    def _model(self, mem: NativeMemory, view: int, base: int, chat: str) -> int:
        detail = view
        for _ in range(10):
            if mem.pointer(detail) == base + CHAT_DETAIL:
                break
            detail = mem.pointer(mem.private(detail) + 16)
            if not detail:
                raise SnapshotChanged("missing chat detail widget")
        else:
            raise SnapshotChanged("missing chat detail widget")
        queue = deque([(detail, 0)])
        visited: set[int] = set()
        matches = []
        while queue and len(visited) < 2048:
            address, depth = queue.popleft()
            if address in visited:
                continue
            visited.add(address)
            if mem.pointer(address) == base + MESSAGE_VIEW:
                matches.append(address)
                continue
            if depth < 8:
                queue.extend((child, depth + 1) for child in mem.children(address))
        if len(matches) != 1:
            raise SnapshotChanged("expected one message view in the selected conversation")
        message_view = matches[0]
        if mem.string(message_view + 0x208, 128).decode() != chat:
            raise SnapshotChanged("the message view is changing conversations")
        model = mem.pointer(message_view + 0x1E8)
        if (not model or mem.pointer(model) != base + MESSAGE_MODEL
                or mem.string(model + 0x98, 128).decode() != chat):
            raise SnapshotChanged("the selected conversation message model is not ready")
        return model

    def _snapshot_once(self, mem: NativeMemory, widgets: _Widgets, base: int, chat: str,
                       after: int | None, limit: int | None) -> list[NativeMessage]:
        if not self._valid(mem, widgets, chat, base):
            raise SnapshotChanged("the selected conversation changed")
        model = self._model(mem, widgets.view, base, chat)
        vector = mem.read(model + 0x80, 16)
        start, end = struct.unpack("<QQ", vector)
        size = end - start
        if size < 0 or size % 16 or size > 16 * 20000:
            raise SnapshotChanged("unexpected chat message array length")
        records = mem.read(start, size) if size else b""
        entries = [pointer for pointer, _ in struct.iter_unpack("<QQ", records)]
        selected: list[tuple[int, int]] = []
        # Rows are laid out by time, local ids by arrival, and the two can disagree: a new
        # contact's friend-request greeting (id 2) sits above the "you added X" notice (id 1);
        # offline messages synced after a relogin do the same. So past the cursor keep looking
        # a little further instead of stopping (or failing) at the first old row.
        old_run = 0
        for address in reversed(entries):
            if not address:
                continue
            try:
                vtable = mem.pointer(address)
                if not base <= vtable < base + 0xB000000:
                    continue
                local_id = mem.u32(address + 0x194)
                if vtable != base + TEXT_ROW and not self._message_row(mem, address):
                    continue      # day separators and other non-message rows
            except (SnapshotChanged, OSError):
                continue
            if after is not None:
                if local_id <= after:
                    old_run += 1
                    if old_run >= LATE_ROW_WINDOW:
                        break
                    continue
                old_run = 0
            selected.append((address, local_id))
            if limit and after is None and len(selected) >= limit:
                break
        if after is not None:
            selected.sort(key=lambda row: row[1])
            if limit:
                selected = selected[-limit:]
        else:
            selected.reverse()
        messages = []
        for address, local_id in selected:
            timestamp = mem.pointer(address + 0x1C0)
            if not local_id or not 1_000_000_000_000 <= timestamp < 5_000_000_000_000:
                continue
            text_row = mem.pointer(address) == base + TEXT_ROW
            try:
                raw = mem.string(address + 0x1D8, 1024 * 1024).decode(errors="replace")
            except SnapshotChanged:
                if text_row:
                    raise
                raw = ""        # a media row whose body is elsewhere
            source = mem.string(address + 0x130, 256).decode()
            recipient = mem.string(address + 0x148, 256).decode()
            # +0x130/+0x148 are from/to; in groups "from" is the room for incoming
            # rows, and the real author is at +0x160 (nickname in this chat at +0x368).
            sender = mem.string(address + 0x160, 256).decode() or source
            nickname = mem.string(address + 0x368, 256).decode(errors="replace")
            msg_type = mem.u32(address + 0x128) & 0xFFFF
            parsed = parse_content(raw, chat)
            if msg_type != 1 and parsed["kind"] == "text" and not raw.strip():
                parsed = {"text": "", "kind": TYPE_KINDS.get(msg_type, "app")}
            extra = self._row_media(mem, address, msg_type)
            uuid = ""
            if msg_type in (3, 43, 47):
                try:
                    source_xml = mem.string(address + 0x1F0, 64 * 1024).decode(errors="replace")
                    uuid = _tag(source_xml, "uuid").rstrip("_")
                except (SnapshotChanged, OSError):
                    uuid = ""
            if extra.get("sticker"):
                parsed.update(parse_content(extra["sticker"], chat), sticker=extra["sticker"])
            if extra.get("transcript"):
                parsed.update(text=extra["transcript"], kind="voice")
            if msg_type == 50 and not parsed["text"]:
                parsed["text"] = "[通话]"
            messages.append(NativeMessage(
                chat, local_id, timestamp, parsed["text"], sender, recipient,
                sender_name=nickname, kind=parsed["kind"],
                quote_sender=parsed.get("quote_sender", ""), quote=parsed.get("quote", ""),
                msg_type=msg_type, media_md5=extra.get("md5") or parsed.get("md5", ""),
                sticker=parsed.get("sticker", ""), uuid=uuid, svrid=mem.pointer(address + 0x1B0),
                quote_svrid=parsed.get("quote_svrid", 0),
                quote_uuid=parsed.get("quote_uuid", ""), quote_md5=parsed.get("quote_md5", "")))
        if (mem.read(model + 0x80, 16) != vector or
                (size and mem.read(start, size) != records)):
            raise SnapshotChanged("the conversation updated during its snapshot")
        return messages

    @staticmethod
    def _message_row(mem: NativeMemory, address: int) -> bool:
        """Media/app rows share the text row's base layout: id, type, ms timestamp, sender."""
        local_id = mem.u32(address + 0x194)
        msg_type = mem.u32(address + 0x128) & 0xFFFF
        timestamp = mem.pointer(address + 0x1C0)
        if not local_id or msg_type not in TYPE_KINDS or not 1_000_000_000_000 <= timestamp < 5_000_000_000_000:
            return False
        try:
            return bool(mem.string(address + 0x130, 256))
        except SnapshotChanged:
            return False

    @staticmethod
    def _row_media(mem: NativeMemory, address: int, msg_type: int) -> dict:
        """Type-specific fields of a media row (verified on 4.1.13.29)."""
        def text(offset: int, limit: int = 256) -> str:
            try:
                return mem.string(address + offset, limit).decode(errors="replace")
            except (SnapshotChanged, OSError):
                return ""
        if msg_type == 3:
            md5 = text(0x2A8, 64)
            return {"md5": md5} if _MD5.fullmatch(md5) else {}
        if msg_type == 43:
            md5 = text(0x2C0, 64)
            return {"md5": md5} if _MD5.fullmatch(md5) else {}
        if msg_type == 34:
            spoken = text(0x228, 64 * 1024).strip()
            return {"transcript": spoken} if spoken else {}
        if msg_type == 47:
            try:
                info = mem.pointer(address + 0x358)
                xml = mem.string(info + 0x130, 64 * 1024).decode(errors="replace")
            except (SnapshotChanged, OSError):
                return {}
            return {"sticker": xml} if "<emoji" in xml else {}
        return {}

    @queued
    def snapshot(self, chat: str, after: int | None = None,
                 limit: int | None = None, timeout: float = 3.0) -> list[NativeMessage]:
        pid, base = self.ensure_process()
        widgets = self.ensure_open(chat)
        deadline = time.monotonic() + timeout
        while True:
            try:
                with _open_mem(pid) as mem:
                    messages = self._snapshot_once(mem, widgets, base, chat, after, limit)
                group = chat.endswith("@chatroom")
                if group:
                    # The owner's nickname in this group, learned from their own rows.
                    for message in messages:
                        if message.sender == self.owner and message.sender_name:
                            self.group_nicks[chat] = message.sender_name
                    names = {self.display_name(self.owner), self.group_nicks.get(chat, "")} - {"", self.owner}
                for message in messages:
                    message.is_group = group
                    message.reply_to_me = bool(self.owner) and message.quote_sender == self.owner
                    if group:
                        message.mentions_me = ("@所有人" in message.text or
                                               any(f"@{name}" in message.text for name in names))
                return messages
            except SnapshotChanged:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.12)

    def history(self, chat: str, limit: int) -> list[NativeMessage]:
        try:
            return self.snapshot(chat, limit=max(1, min(limit, 5000)))
        except NativeError as error:
            if "无法定位微信会话列表" not in str(error):
                raise
            return self._database_messages(chat, None, limit)

    def read_new(self, chat: str, after: int, limit: int = 100) -> list[NativeMessage]:
        try:
            return self.snapshot(chat, after=after, limit=limit)
        except NativeError as error:
            if "无法定位微信会话列表" not in str(error):
                raise
            return self._database_messages(chat, after, limit)

    def _database_messages(self, chat: str, after: int | None, limit: int) -> list[NativeMessage]:
        from .db import WeChatDB
        database = WeChatDB(self.instance, snapshot=False)
        rows = database.history(chat, database.self_id, max(1, min(limit, 5000)), after=after)
        messages = []
        for row in rows:
            content = row["text"]
            sender = row["sender"] or (database.self_id if row["outgoing"] else chat)
            group = chat.endswith("@chatroom")
            if group and not row["outgoing"] and (match := re.match(r"^([\w@.\-]+):\n", content)):
                sender = sender if sender != chat else match[1]
                content = content[match.end():]
            kind = row["kind"]
            quote = quote_sender = ""
            if kind in ("text", "app"):
                parsed = parse_content(content, chat)
                content, kind = parsed["text"], parsed["kind"]
                quote = parsed.get("quote", "")
                quote_sender = parsed.get("quote_sender", "")
            elif kind != "system":
                content = ""
            messages.append(NativeMessage(
                chat, row["local_id"], int(row["ts"] * 1000), content, sender, database.self_id,
                is_group=group, kind=kind, quote=quote, quote_sender=quote_sender,
                reply_to_me=quote_sender == database.self_id,
                mentions_me=group and "@所有人" in content, msg_type=row["type"],
            ))
        return messages

    # -- database ----------------------------------------------------------
    def _db(self, name: str) -> Path:
        return self.storage / name

    def _sql(self, name: str, query: str) -> list[str]:
        return sqlcipher(self._db(name), query, caches=self.instance.key_files())

    def session_rows(self, chats: set[str]) -> dict[str, SessionInfo]:
        if not chats:
            return {}
        filters = ",".join(f"X'{chat.encode().hex()}'" for chat in chats)
        rows = self._sql("session/session.db",
                         "SELECT HEX(CAST(username AS BLOB)), last_timestamp, "
                         "coalesce(last_msg_locald_id,0), coalesce(last_msg_type,0) "
                         f"FROM SessionTable WHERE CAST(username AS BLOB) IN ({filters})")
        result = {}
        for line in rows:
            match = SESSION_LINE.fullmatch(line)
            if not match:
                continue
            try:
                chat = bytes.fromhex(match[1]).decode()
            except (ValueError, UnicodeError):
                continue
            result[chat] = SessionInfo(int(match[2]), int(match[3]), int(match[4]))
        return result

    def session_list(self, limit: int = 300) -> list[SessionRow]:
        """The chat list (newest first): unread count, last sender and preview per chat."""
        rows = self._sql("session/session.db",
                         "SELECT HEX(CAST(username AS BLOB)) || '|' || coalesce(unread_count,0) || '|' || "
                         "coalesce(last_timestamp,0) || '|' || coalesce(last_msg_locald_id,0) || '|' || "
                         "coalesce(last_msg_type,0) || '|' || HEX(CAST(coalesce(last_msg_sender,'') AS BLOB)) "
                         "|| '|' || HEX(CAST(coalesce(summary,'') AS BLOB)) FROM SessionTable "
                         "WHERE coalesce(is_hidden,0)=0 "
                         f"ORDER BY last_timestamp DESC LIMIT {max(1, min(limit, 2000))}")
        result = []
        for line in rows:
            parts = line.strip().split("|")
            if len(parts) != 7:
                continue
            try:
                chat, sender, summary = (bytes.fromhex(parts[i]).decode(errors="replace") for i in (0, 5, 6))
                numbers = [int(parts[i]) for i in (1, 2, 3, 4)]
            except ValueError:
                continue
            if chat == self.owner or not (chat == "filehelper" or self._private_chat(chat)
                                          or chat.endswith("@chatroom")):
                continue
            result.append(SessionRow(chat, *numbers, sender, summary))
        return result

    def session_record(self, chat: str) -> SessionInfo | None:
        return self.session_rows({chat}).get(chat)

    def recent_private_chats(self, limit: int = 200) -> list[tuple[str, SessionInfo]]:
        rows = self._sql("session/session.db",
                         "SELECT HEX(CAST(username AS BLOB)), last_timestamp, "
                         "coalesce(last_msg_locald_id,0), coalesce(last_msg_type,0) "
                         f"FROM SessionTable ORDER BY last_timestamp DESC LIMIT {max(1, min(limit, 500))}")
        result = []
        for line in rows:
            match = SESSION_LINE.fullmatch(line)
            if not match:
                continue
            try:
                chat = bytes.fromhex(match[1]).decode()
            except (ValueError, UnicodeError):
                continue
            if chat == self.owner or chat == "filehelper" or not self._private_chat(chat):
                continue
            result.append((chat, SessionInfo(int(match[2]), int(match[3]), int(match[4]))))
        return result

    def readable_chats(self, limit: int = 400, include_groups: bool = True) -> list[tuple[str, int]]:
        """(chat, unread_count) for real conversations in the session list, newest first."""
        rows = self._sql("session/session.db",
                         "SELECT HEX(CAST(username AS BLOB)) || '|' || coalesce(unread_count,0) "
                         f"FROM SessionTable WHERE coalesce(is_hidden,0)=0 "
                         f"ORDER BY last_timestamp DESC LIMIT {max(1, min(limit, 2000))}")
        result = []
        for line in rows:
            raw, _, unread = line.strip().partition("|")
            try:
                chat = bytes.fromhex(raw).decode()
            except (ValueError, UnicodeError):
                continue
            group = chat.endswith("@chatroom")
            if chat in (self.owner, "filehelper") or not (self._private_chat(chat) or (group and include_groups)):
                continue
            result.append((chat, int(unread or 0)))
        return result

    @staticmethod
    def _private_chat(chat: str) -> bool:
        return not re.match(
            r"(?:.*@chatroom$|gh_.*|brand.*|weixin|fmessage|medianote|newsapp|"
            r"notifymessage|tmessage|qqmail|qmessage|floatbottle|shakemessage|mphelper|@.*)",
            chat, re.I)

    def contacts(self) -> dict[str, dict[str, str]]:
        if self._contacts and time.time() - self._contacts_at < 600:
            return self._contacts
        rows = self._sql("contact/contact.db",
                         "SELECT HEX(CAST(username AS BLOB)), "
                         "HEX(CAST(coalesce(remark,'') AS BLOB)), "
                         "HEX(CAST(coalesce(nick_name,'') AS BLOB)), coalesce(verify_flag,0) "
                         "FROM contact WHERE coalesce(delete_flag,0)=0")
        contacts, verified = {}, set()
        for line in rows:
            parts = line.split("|")
            if len(parts) != 4:
                continue
            try:
                username = bytes.fromhex(parts[0]).decode()
                if int(parts[3]):
                    verified.add(username)
                    continue
                remark = bytes.fromhex(parts[1]).decode("utf-8", "replace")
                nick = bytes.fromhex(parts[2]).decode("utf-8", "replace")
            except (ValueError, UnicodeError):
                continue
            contacts[username] = {"remark": remark, "nick": nick}
        self._contacts, self._verified_accounts, self._contacts_at = contacts, verified, time.time()
        return contacts

    def verified_accounts(self) -> set[str]:
        """Account IDs marked by WeChat as verified (for example public feeds)."""
        self.contacts()
        return self._verified_accounts.copy()

    def members(self, chat: str) -> list[dict[str, str]]:
        """A group's members as the @ picker knows them: wxid, group nickname (if set), remark,
        nickname and their pinyin. From contact.db (chatroom_member + chat_room.ext_buffer)."""
        if not chat.endswith("@chatroom"):
            raise NativeError("只有群聊有成员列表")
        hexed = lambda column: f"HEX(CAST(coalesce({column},'') AS BLOB))"  # noqa: E731
        room = self._sql("contact/contact.db",
                         f"SELECT id, HEX(ext_buffer) FROM chat_room WHERE username = '{chat}'")
        if not room or "|" not in room[0]:
            raise NativeError(f"找不到群 {chat} 的成员信息")
        room_id, buffer = room[0].split("|", 1)
        group_nicks = _chatroom_nicknames(bytes.fromhex(buffer))
        usernames = [bytes.fromhex(u).decode() for u in self._sql(
            "contact/contact.db",
            "SELECT HEX(CAST(n.username AS BLOB)) FROM chatroom_member m JOIN name2id n "
            f"ON n.rowid = m.member_id WHERE m.room_id = {int(room_id)}") if u]
        people: dict[str, dict[str, str]] = {}
        for table in ("stranger", "contact"):                 # a friend's own row wins
            columns = ", ".join(hexed(c) for c in ("username", "remark", "nick_name", "quan_pin",
                                                   "pin_yin_initial", "remark_quan_pin",
                                                   "remark_pin_yin_initial"))
            for line in self._sql("contact/contact.db", f"SELECT {columns} FROM {table}"):
                parts = [bytes.fromhex(p).decode("utf-8", "replace") for p in line.split("|")]
                if len(parts) == 7 and parts[0] in usernames:
                    people[parts[0]] = dict(zip(("remark", "nick", "pinyin", "initials",
                                                 "remark_pinyin", "remark_initials"), parts[1:]))
        return [{"username": u, "group_nick": group_nicks.get(u, ""),
                 **people.get(u, {"remark": "", "nick": ""})} for u in usernames]

    def find_member(self, chat: str, query: str) -> list[dict[str, str]]:
        """Members matching ``query`` the way the @ picker searches: group nickname, remark,
        nickname, wxid, or pinyin (full or initials). Best matches first: exact, prefix, substring."""
        want = query.strip().lstrip("@").casefold()
        if not want:
            return []
        scored = []
        for member in self.members(chat):
            fields = [member.get(k, "") for k in ("group_nick", "remark", "nick", "username", "pinyin",
                                                  "initials", "remark_pinyin", "remark_initials")]
            names = [f.casefold() for f in fields if f]
            rank = (0 if want in names else 1 if any(n.startswith(want) for n in names)
                    else 2 if any(want in n for n in names) else None)
            if rank is not None:
                scored.append((rank, member))
        scored.sort(key=lambda pair: pair[0])
        return [dict(m, rank=rank) for rank, m in scored]

    def resolve_member(self, chat: str, who: str) -> str:
        """A wxid, or a name the way the @ list finds it -> the member's wxid. Raises when nobody
        or more than one member matches best (exact beats prefix beats substring)."""
        if any(m["username"] == who for m in self.members(chat)):
            return who
        found = self.find_member(chat, who)
        if not found:
            raise NativeError(f"群里没有叫 {who!r} 的人")
        best = [m for m in found if m["rank"] == found[0]["rank"]]
        if len(best) > 1:
            names = "、".join(m["group_nick"] or m.get("remark") or m.get("nick") or m["username"]
                             for m in best[:6])
            raise NativeError(f"{who!r} 对应好几个人：{names}；说得更具体一点")
        return best[0]["username"]

    def member_name(self, chat: str, username: str) -> str:
        """How a group member shows up in this group: group nickname, else remark, else nickname."""
        try:
            member = next((m for m in self.members(chat) if m["username"] == username), None)
        except NativeError:
            member = None
        if member:
            return member["group_nick"] or member.get("remark") or member.get("nick") or username
        return self.display_name(username)

    def display_name(self, username: str) -> str:
        if username == "filehelper":
            return "文件传输助手"
        contact = self.contacts().get(username, {})
        return contact.get("remark") or contact.get("nick") or username

    def resolve(self, names: list[str]) -> list[str]:
        contacts = self.contacts()
        by_name: dict[str, set[str]] = defaultdict(set)
        for username, contact in contacts.items():
            for value in (contact.get("remark", ""), contact.get("nick", "")):
                if value:
                    by_name[value.casefold()].add(username)
        result = []
        for raw in names:
            name = raw.strip()
            if not name:
                continue
            if name.casefold() in FILEHELPER_ALIASES:
                result.append("filehelper")
                continue
            if re.fullmatch(r"(?:wxid_[0-9A-Za-z]+|gh_[0-9A-Za-z]+|\d+@chatroom|filehelper)", name):
                result.append(name)
                continue
            users = by_name.get(name.casefold(), set())
            if len(users) != 1:
                raise NativeError(f"联系人 {name!r} 匹配到 {len(users)} 个账号；请使用 wxid 或唯一备注")
            result.append(next(iter(users)))
        return list(dict.fromkeys(result))

    # -- gdb / send --------------------------------------------------------
    def _run_gdb(self, pid: int, config: dict) -> list[str]:
        try:
            tracer = int(Path(f"/proc/{pid}/status").read_text().split("TracerPid:")[1].split()[0])
        except (OSError, IndexError, ValueError):
            tracer = 0
        if tracer:
            raise NativeError("微信正被另一个调试器占用（多半是登录时的密钥断点，登录完成后会自动脱开）")
        support = Path(__file__).with_name("_gdb_ops.py").resolve()
        entry = {"select": "select_session", "button": "click_button", "menu": "message_menu",
                 "refer": "clear_refer"}.get(config["mode"], "run_test")
        commands = [
            "set pagination off", "set confirm off", "set debuginfod enabled off",
            "set auto-solib-add off", "set print thread-events off", "set sysroot /",
            "set unwindonsignal on", "set language c", f"file {WECHAT_EXE}",
            f"attach {pid}", "thread 1", f"source {support}",
            "python", "try:", "    wait_for_idle()", f"    {entry}({config!r})",
            "except Exception as error:",
            '    print("NATIVE_ABORT " + str(error), flush=True)', "end", "detach", "quit",
        ]
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "operation.gdb"
            script.write_text("\n".join(commands) + "\n")
            try:
                child = subprocess.Popen(
                    ["gdb", "-nx", "-nh", "-batch", "-x", str(script)],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                )
                try:
                    output, _ = child.communicate(timeout=30)
                except subprocess.TimeoutExpired:
                    # Interrupt the call and let gdb detach; never leave WeChat stopped.
                    child.send_signal(signal.SIGINT)
                    try:
                        output, _ = child.communicate(timeout=10)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        output, _ = child.communicate(timeout=5)
                    finally:
                        try:
                            os.kill(pid, signal.SIGCONT)
                        except OSError:
                            pass
            except (OSError, subprocess.SubprocessError) as error:
                raise NativeError("无法启动 gdb；检查 ptrace 权限") from error
        reports = [line for line in output.splitlines() if line.startswith("NATIVE_")]
        if not reports:
            tail = "\n".join(output.splitlines()[-6:])
            raise NativeError(f"微信原生调试器没有返回结果: {tail}")
        return reports

    def _assert_reply_fresh(self, chat: str, seen_id: int):
        rows = self.snapshot(chat, after=seen_id, limit=50)
        owner = self.owner
        if any(row.local_id > seen_id and row.sender and row.sender != owner
               and row.kind != "system" for row in rows):
            raise StaleReply("微信已有新消息，旧回复没发，等 agent 重新看")

    def _send_in_background(self, pid: int, config: dict) -> list[str]:
        seen_id = config.get("seen_id")
        if seen_id is not None:
            self._assert_reply_fresh(config["recipient"], seen_id)
        reports = self._run_gdb(pid, {**config, "mode": "stage"})
        if DRAFT_BLOCKED in reports and self._clear_own_draft(pid, config):
            reports = self._run_gdb(pid, {**config, "mode": "stage"})
        for delay in DRAFT_SETTLE_DELAYS:
            if DRAFT_BLOCKED not in reports or "NATIVE_PREFLIGHT_OK" in reports:
                break
            # The stage hook rejected the input before writing anything. Let
            # the editor finish clearing a previous send before trying again.
            time.sleep(delay)
            if self.owner_active():
                return ["NATIVE_ABORT 微信在前台，取消发送"]
            if seen_id is not None:
                self._assert_reply_fresh(config["recipient"], seen_id)
            reports = self._run_gdb(pid, {**config, "mode": "stage"})
        if "NATIVE_DRAFT_VERIFIED" not in reports:
            return reports
        staged = next((r.split(" ", 1)[1] for r in reports if r.startswith("NATIVE_DRAFT_TEXT ")), None)
        if staged is not None:
            config = {**config, "message": json.loads(staged)}
        self._remember_draft(config["recipient"], config["message"])
        click_attempted = False
        try:
            for _ in range(5):
                time.sleep(0.15)
                if self.owner_active():
                    reports.append("NATIVE_ABORT 微信在前台，取消发送")
                    break
                state = self._run_gdb(pid, {**config, "mode": "inspect"})
                if "NATIVE_STAGE_STATE text_matches=True send_enabled=True" not in state:
                    continue
                if seen_id is not None:
                    self._assert_reply_fresh(config["recipient"], seen_id)
                # A failed debugger call may have clicked before losing the
                # report. Leave the editor alone in that ambiguous case.
                click_attempted = True
                result = self._run_gdb(pid, {**config, "mode": "click"})
                click_attempted = "NATIVE_CLICK_STARTED" in result
                reports.extend(result)
                break
            else:
                reports.append("NATIVE_ABORT 发送按钮没有变为可用")
        finally:
            if not click_attempted:
                reports.extend(self._run_gdb(pid, {**config, "mode": "clear"}))
        return reports

    # -- drafts this client wrote ------------------------------------------------------------
    # Every send stages its text in the input field first. If something goes wrong after that (a
    # click whose outcome was unclear, a killed process), the draft stays and each later send refuses
    # to start ("A draft or other sendable content is already present"). WeChat empties the field on
    # a successful send, so a leftover that is exactly what wxkit staged was never sent and is safe to
    # remove; anything else may be the owner typing and is left alone.
    def _drafts_path(self) -> Path:
        return wxkit_home() / "staged-drafts.json"

    def _remember_draft(self, chat: str, text: str):
        try:
            path = self._drafts_path()
            drafts = json.loads(path.read_text()) if path.exists() else {}
            drafts[f"{self.instance.label}|{chat}"] = text
            path.write_text(json.dumps(drafts, ensure_ascii=False))
        except (OSError, ValueError):
            pass

    def _clear_own_draft(self, pid: int, config: dict) -> bool:
        try:
            drafts = json.loads(self._drafts_path().read_text())
        except (OSError, ValueError):
            return False
        mine = drafts.get(f"{self.instance.label}|{config['recipient']}")
        if not mine:
            return False
        current = next((json.loads(r.split(" ", 1)[1]) for r in self._run_gdb(pid, {**config, "mode": "read"})
                        if r.startswith("NATIVE_EDITOR_TEXT ")), None)
        if current != mine:
            return False
        cleared = "NATIVE_DRAFT_CLEARED" in self._run_gdb(pid, {**config, "mode": "clear", "message": mine})
        if cleared:
            log.info("wxkit: removed a leftover draft it had staged in %s", config["recipient"])
        return cleared

    # -- quote -----------------------------------------------------------------------------
    def _message_cell(self, local_id: int) -> int | None:
        """The on-screen cell (widget) showing message ``local_id`` in the open chat, if visible."""
        pid, base = self.ensure_process()
        heap, anonymous = _ranges(pid)
        views = self._scan_ranges(([heap] if heap else []) + anonymous,
                                  {"view": struct.pack("<Q", base + MESSAGE_VIEW)})["view"]
        with _open_mem(pid) as mem:
            for view in views:
                try:
                    lists = [c for c in mem.children(view) if mem.pointer(c) == base + RECYCLER_LIST]
                    for recycler in lists:
                        for viewport in mem.children(recycler):
                            for cell in mem.children(viewport):
                                row = mem.pointer(cell + 0x230)
                                if 0x10000 < row < 0x7FFFFFFFFFFF and mem.u32(row + 0x194) == local_id \
                                        and mem.pointer(cell + 0x358):
                                    return cell
                except (SnapshotChanged, OSError, struct.error):
                    continue
        return None

    @queued
    def quote(self, chat: str, local_id: int):
        """Put message ``local_id`` in the quote bar above the input field (its menu's "Quote"), the
        way a right-click → Quote does. The next send in this chat goes out as a reply to it."""
        pid, base = self.ensure_process()
        widgets = self.ensure_open(chat)
        cell = self._message_cell(local_id)
        if cell is None:
            raise NativeError(f"消息 {local_id} 不在聊天窗口的可见范围内（只能引用最近显示出来的消息）")
        before = self._focus()
        reports = self._run_gdb(pid, {"base": base, "mode": "menu", "cell": cell, "local_id": local_id,
                                      "labels": list(QUOTE_LABELS), "view": widgets.view})
        self.instance.restore_focus(before)
        if not any(r.startswith("NATIVE_MENU_CLICKED") for r in reports):
            raise NativeError(next((r for r in reports if r.startswith("NATIVE_ABORT")), "引用失败"))

    @queued
    def clear_quote(self, chat: str) -> bool:
        """Cancel a pending quote in this chat (the ✕ on the quote bar). True if there was one."""
        pid, base = self.ensure_process()
        widgets = self.ensure_open(chat)
        reports = self._run_gdb(pid, {"base": base, "mode": "refer", "view": widgets.view})
        if any(r.startswith("NATIVE_ABORT") for r in reports):
            raise NativeError(next(r for r in reports if r.startswith("NATIVE_ABORT")))
        return "NATIVE_REFER_CLEARED" in reports

    @queued
    def send(self, chat: str, text: str, *, seen_id: int | None = None,
             mentions: list[str] | tuple[str, ...] = (), quote: int | None = None) -> Receipt:
        """``quote``: the local id of a message in this chat to reply to (shown above the text)."""
        if quote is None:
            return self._send_text(chat, text, seen_id=seen_id, mentions=mentions)
        self.quote(chat, quote)
        try:
            return self._send_text(chat, text, seen_id=seen_id, mentions=mentions)
        except BaseException:
            try:
                self.clear_quote(chat)        # never leave a quote that the next message would carry
            except NativeError:
                log.warning("wxkit: could not cancel the pending quote in %s", chat)
            raise

    def _send_text(self, chat: str, text: str, *, seen_id: int | None = None,
                   mentions: list[str] | tuple[str, ...] = ()) -> Receipt:
        """Send ``text``; in a group, ``mentions`` (wxids) are @-ed first, the way WeChat's own
        @ picker inserts them (a real mention: the member is notified, not just "@name" text)."""
        text = text.strip()
        if not text or len(text) > 150 or "\0" in text:
            raise NativeError("微信单条消息需要 1–150 个字符")
        if mentions and not chat.endswith("@chatroom"):
            raise NativeError("只有群聊里能 @ 人")
        wanted = list(dict.fromkeys(self.resolve_member(chat, m) for m in mentions))
        pairs = [[m, self.member_name(chat, m)] for m in wanted]
        binary = text.encode()
        if len(binary) > 600:
            raise NativeError("微信单条消息编码后过长")
        before = self._focus()
        if self.owner_active():
            raise NativeError("微信在前台；请先切到其他窗口")
        pid, base = self.ensure_process()
        widgets = self.ensure_open(chat)
        baseline = self.session_record(chat)
        reports = self._send_in_background(pid, {
            "base": base, "view": widgets.view, "editor": widgets.editor,
            "button": widgets.button, "recipient": chat, "message": text, "seen_id": seen_id,
            **({"mentions": pairs} if pairs else {}),
        })
        if "NATIVE_CLICK_STARTED" in reports:
            self.instance.restore_focus(before)
        if "NATIVE_CLICK_STARTED" not in reports:
            abort = next((r for r in reports if r.startswith("NATIVE_ABORT")),
                         "微信原生发送没有触发")
            raise NativeError(abort)
        # Confirm from the native chat tail first (fast), then from the session DB.
        try:
            rows = self.snapshot(chat, after=(baseline.local_id if baseline else 0), limit=10)
            for row in reversed(rows):
                if row.sender == self.owner and (row.text == text or (pairs and row.text.endswith(text))):
                    return Receipt(row.local_id, row.timestamp_ms / 1000, True, True,
                                   tuple(reports))
        except NativeError:
            pass
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            current = self.session_record(chat)
            if current and current.local_id > (baseline.local_id if baseline else 0):
                return Receipt(current.local_id, current.timestamp, True, False, tuple(reports))
            time.sleep(0.2)
        return Receipt(0, time.time(), False, False, tuple(reports))

    @queued
    def send_image(self, chat: str, path: Path, *, seen_id: int | None = None) -> Receipt:
        """Send a picture the way a paste does; ``path`` must be readable inside WeChat's sandbox."""
        path = Path(path)
        if not path.is_file() or path.suffix.lower() not in IMAGE_SUFFIXES:
            raise NativeError("只能发送本地的 jpg/png/gif/webp 图片")
        before = self._focus()
        if self.owner_active():
            raise NativeError("微信在前台；请先切到其他窗口")
        pid, base = self.ensure_process()
        widgets = self.ensure_open(chat)
        baseline = self.session_record(chat)
        reports = self._send_in_background(pid, {
            "base": base, "view": widgets.view, "editor": widgets.editor,
            "button": widgets.button, "recipient": chat, "message": OBJECT_CHAR,
            "uri": path.resolve().as_uri(), "seen_id": seen_id,
        })
        if "NATIVE_CLICK_STARTED" in reports:
            self.instance.restore_focus(before)
        else:
            raise NativeError(next((r for r in reports if r.startswith("NATIVE_ABORT")), "微信原生发送图片没有触发"))
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                rows = self.snapshot(chat, after=(baseline.local_id if baseline else 0), limit=10)
            except NativeError:
                rows = []
            for row in reversed(rows):
                if row.sender == self.owner and row.msg_type == 3:
                    return Receipt(row.local_id, row.timestamp_ms / 1000, True, True, tuple(reports))
            time.sleep(0.3)
        return Receipt(0, time.time(), False, False, tuple(reports))

    # -- diagnostics -------------------------------------------------------
    # -- other client buttons ------------------------------------------------
    def buttons(self) -> list[dict]:
        """Live client buttons (Send, Log In, OK, Switch Account…) with label and state."""
        pid, base = self.ensure_process()
        heap, anonymous = _ranges(pid)
        scanned = self._scan_ranges(([heap] if heap else []) + anonymous,
                                    {"outline": struct.pack("<Q", base + BUTTON),
                                     "link": struct.pack("<Q", base + XBUTTON)})
        found = {a: kind for kind, addresses in scanned.items() for a in addresses}
        result = []
        with open(f"/proc/{pid}/mem", "rb", buffering=0) as stream:
            def read(address: int, size: int) -> bytes:
                return os.pread(stream.fileno(), size, address)

            for address in sorted(found):
                try:
                    data = struct.unpack("<Q", read(address + 0x120, 8))[0]
                    _, size, _, _, offset = struct.unpack("<iIIIq", read(data, 24))
                    if not 0 < size < 64 or not 0 < offset < 2**31:
                        continue
                    label = read(data + offset, size * 2).decode("utf-16-le")
                    widget = struct.unpack("<Q", read(address + 0x28, 8))[0]
                    attributes = struct.unpack("<I", read(widget + 8, 4))[0]
                except (OSError, struct.error, UnicodeDecodeError):
                    continue
                result.append({"address": address, "label": label, "kind": found[address],
                               "visible": bool(attributes >> 15 & 1), "enabled": not attributes & 1})
        return result

    @queued
    def click_button(self, labels: tuple[str, ...] | list[str], address: int | None = None) -> str:
        """Click the one visible, enabled button whose label is in ``labels`` (or exactly ``address``)."""
        from .keys import KeyTrap
        pid, base = self.ensure_process()
        live = [b for b in self.buttons() if b["label"] in labels and b["visible"] and b["enabled"]
                and (address is None or b["address"] == address)]
        if len(live) != 1:
            raise NativeError(f"需要恰好一个可点的按钮 {list(labels)}，找到 {len(live)} 个")
        trap = KeyTrap(self.instance)
        if trap.attached():
            # The login key trap owns ptrace on this client: it clicks for us.
            reply = trap.request("click", {"button": live[0]["address"], "labels": list(labels)})
            if not reply.get("ok"):
                raise NativeError(f"点击按钮失败：{reply.get('error')}")
            return live[0]["label"]
        before = self._focus()
        reports = self._run_gdb(pid, {"base": base, "mode": "button", "button": live[0]["address"],
                                      "labels": list(labels)})
        self.instance.restore_focus(before)
        if "NATIVE_BUTTON_CLICK_RETURNED" not in reports:
            raise NativeError(next((r for r in reports if r.startswith("NATIVE_ABORT")), "点击按钮失败"))
        return live[0]["label"]

    def _row_of_button(self, button: int) -> int | None:
        """The native message row a chat-view button belongs to (walks up to the message item)."""
        pid, base = self.ensure_process()
        with open(f"/proc/{pid}/mem", "rb", buffering=0) as stream:
            def pointer(address: int) -> int:
                if not 0x10000 < address < 0x7FFFFFFFFFFF:
                    return 0
                try:
                    return struct.unpack("<Q", os.pread(stream.fileno(), 8, address))[0]
                except (OSError, struct.error):
                    return 0
            widget = button
            for _ in range(10):
                if pointer(widget) == base + MESSAGE_ITEM:
                    return pointer(widget + 0x230) or None
                widget = pointer(pointer(widget + 8) + 16)      # QObjectPrivate::parent
                if not widget:
                    return None
        return None

    def transcribe(self, chat: str, local_id: int, timeout: float = 20.0) -> str:
        """WeChat's own speech-to-text for one voice message ("Convert to text" under it).

        Opens the chat, clicks the button that belongs to exactly this message
        (checked through the message item's row: local id and chat), then waits
        for the client to fill in the transcript.  Returns the text ("" if
        WeChat produced none in time).
        """
        def current() -> NativeMessage | None:
            return next((m for m in self.history(chat, 200) if m.local_id == local_id), None)

        with self._client_queue.turn():
            row = current()
            if row is None:
                raise NativeError(f"消息 {local_id} 不在 {chat} 已加载的范围内")
            if row.kind != "voice" or row.msg_type & 0xFFFF != 34:
                raise NativeError(f"消息 {local_id} 不是语音")
            if row.text:
                return row.text
            self._start_transcription(chat, local_id)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(0.5)
            row = current()
            if row is not None and row.text:
                return row.text
        return ""

    def _start_transcription(self, chat: str, local_id: int):
        self.ensure_open(chat)
        pid, base = self.ensure_process()
        target = None
        for button in self.buttons():
            if button["label"] not in TRANSCRIBE_LABELS or not button["visible"]:
                continue
            native_row = self._row_of_button(button["address"])
            if not native_row:
                continue
            try:
                with _open_mem(pid) as mem:
                    row_id = struct.unpack("<I", mem.read(native_row + 0x194, 4))[0]
            except (SnapshotChanged, OSError, struct.error):
                continue
            if row_id == local_id:
                target = button["address"]
                break
        if target is None:
            raise NativeError(f"界面上没有消息 {local_id} 的“转文字”按钮（不在可见范围，或已经转过）")
        self.click_button(TRANSCRIBE_LABELS, address=target)

    def doctor(self) -> dict:
        try:
            storage = str(self.storage)
        except NativeError as error:
            return {"instance": self.instance.label, "error": str(error)}
        info: dict = {
            "storage": storage, "owner": self.owner,
            "instance": self.instance.label, "owner_active": self.owner_active(),
            "key_caches": {str(p): p.exists() for p in self.instance.key_files()},
        }
        try:
            pid, base = self.ensure_process()
            info.update(pid=pid, base=hex(base), build_verified=True)
        except NativeError as error:
            info["error"] = str(error)
            return info
        try:
            info["cache"] = bool(self._widgets and self._tables)
            if not self._widgets:
                self._discover()
            with _open_mem(pid) as mem:
                info["widgets_valid"] = bool(self._widgets and self._valid(
                    mem, self._widgets, None, base))
        except NativeError as error:
            info["scan_error"] = str(error)
        try:
            info["contacts"] = len(self.contacts())
        except (NativeError, OSError) as error:
            info["contact_error"] = str(error)
        try:
            info["session_rows"] = len(self.session_rows({self.owner}))
        except (NativeError, OSError) as error:
            info["session_error"] = str(error)
        return info

    def close(self):
        self._widgets = None
