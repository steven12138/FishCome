"""SQLCipher raw keys of the WeChat databases.

WeChat 4.1 leaves ``x'<64-hex key><32-hex salt>'`` strings in its heap around
the moment it opens a database (i.e. right after login).  A key is matched to
its database by the salt (the first 16 bytes of the file), so one cache file
can hold keys for any number of accounts without mixing them up.  The host
client shares wechat-universal-notify's cache; each sandbox has its own.
Format (v1): ``v1`` then ``<salt> <key>`` pairs.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

from .errors import NativeError

KEY_RE = re.compile(r"[0-9a-fA-F]{96}")
_RAW_KEY = re.compile(rb"x'([0-9a-fA-F]{96})'")
MAX_REGION = 512 * 1024 * 1024
CHUNK = 8 * 1024 * 1024


def db_salt(path: Path) -> str:
    with open(path, "rb") as stream:
        return stream.read(16).hex()


def load_keys(path: Path) -> dict[str, str]:
    try:
        parts = Path(path).read_text().split()
    except OSError:
        return {}
    if not parts or parts[0] != "v1":
        return {}
    return {salt: key for salt, key in zip(parts[1::2], parts[2::2]) if KEY_RE.fullmatch(key)}


def save_keys(path: Path, keys: dict[str, str]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("v1\n" + "".join(f"{s} {k}\n" for s, k in sorted(keys.items())))
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def lookup(database: Path, caches: list[Path]) -> str:
    salt = Path(database).read_bytes()[:16].hex()
    for cache in caches:
        if key := load_keys(cache).get(salt):
            return key
    # A database created after the login (message_1.db, media_0.db…): derive it from
    # the account passphrase the login trap kept, verified against its first page.
    for cache in caches:
        if key := derive_key(Path(database), cache):
            return key
    raise NativeError(f"{Path(database).name} 的密钥不在缓存中（{', '.join(map(str, caches))}）；"
                      "微信登录时运行 `wxkit keys --watch` 捕获")


def scan_keys(pid: int, salts: set[str] | None) -> dict[str, str]:
    """Search the anonymous rw mappings of one process for raw keys of these salts (None: every key)."""
    found: dict[str, str] = {}
    want = len(salts) if salts is not None else 1 << 30
    with open(f"/proc/{pid}/maps") as maps, open(f"/proc/{pid}/mem", "rb", buffering=0) as mem:
        for line in maps:
            parts = line.split()
            perms, path = parts[1], (parts[5] if len(parts) > 5 else "")
            if not (perms.startswith("rw") and perms.endswith("p")) or (path and not path.startswith("[")):
                continue
            start, end = (int(x, 16) for x in parts[0].split("-"))
            if end - start > MAX_REGION:
                continue
            pos, tail = start, b""
            while pos < end and len(found) < want:
                try:
                    mem.seek(pos)
                    chunk = mem.read(min(CHUNK, end - pos))
                except OSError:
                    pos += 4096          # guard page inside a region
                    tail = b""
                    continue
                if not chunk:
                    break
                buf = tail + chunk
                for match in _RAW_KEY.finditer(buf):
                    key = match.group(1).decode().lower()
                    if salts is None or key[64:] in salts:
                        found[key[64:]] = key
                tail = buf[-128:]
                pos += len(chunk)
            if len(found) >= want:
                break
    return found


def watch_keys(find_pid, salts: set[str], seconds: float, interval: float = 1.0,
               progress=print, required: set[str] | None = None) -> dict[str, str]:
    """Rescan until every required salt has a key or time runs out.

    ``find_pid`` is called on every pass (returns a pid or None), so a client
    restart during the watch is fine.
    """
    found: dict[str, str] = {}
    deadline = time.monotonic() + seconds
    required = required if required is not None else salts
    passes = 0
    while time.monotonic() < deadline and not required <= found.keys():
        try:
            pid = find_pid()
        except NativeError:
            pid = None
        if pid is not None:
            try:
                new = scan_keys(pid, salts - found.keys())
            except OSError:
                new = {}
            if new:
                found.update(new)
                progress(f"找到 {len(new)} 个密钥（累计 {len(found)}/{len(salts)}）")
        passes += 1
        if passes % 10 == 0:
            progress(f"已扫描 {passes} 轮，{'微信在运行' if pid else '等待微信启动'}，还差 {len(salts) - len(found)} 个")
        time.sleep(interval)
    return found


def harvest(instance, stop, until=None, progress=print, fast=None) -> int:
    """From client start: keep every raw key that shows up, until ``until()`` says enough.

    Keys only exist in memory for a moment while WeChat opens a database (at
    login), and the database files of a fresh account do not exist yet when
    that happens, so nothing is filtered by salt here: every key is stored
    under its own salt and matched to a database later.
    """
    total = 0
    while not stop.is_set() and not (until and until()):
        try:
            pid = instance.pid()
            found = scan_keys(pid, None)
        except (NativeError, OSError):
            found = {}
        if found:
            keys = load_keys(instance.key_cache)
            new = {s: k for s, k in found.items() if keys.get(s) != k}
            if new:
                keys.update(new)
                save_keys(instance.key_cache, keys)
                total += len(new)
                progress(f"新密钥 {len(new)} 个（累计 {total}）")
        stop.wait(0.05 if fast is None or fast() else 5.0)
    return total


def missing(instance) -> list[str]:
    """Needed databases of the logged-in account whose key is not cached yet."""
    storage = instance.storage()
    keys = {}
    for cache in instance.key_files():
        keys.update(load_keys(cache))
    lacking = [p for p in needed_dbs(storage) if p.exists() and db_salt(p) not in keys]
    lacking = [p for p in lacking if not any(derive_key(p, c) for c in instance.key_files())]
    return [str(p.relative_to(storage)) for p in lacking]


def needed_dbs(storage: Path) -> list[Path]:
    """Databases wxkit reads: session and contact (live), message/biz_message/media_N (history, voice)."""
    message = storage / "message"
    history = sorted(p for pattern in ("message_[0-9]*.db", "biz_message_[0-9]*.db", "media_[0-9]*.db")
                     for p in message.glob(pattern))
    return [storage / "session/session.db", storage / "contact/contact.db", *history]


def capture(instance, seconds: float = 120, progress=print) -> dict[str, str]:
    """Capture session/contact keys of a logged-in instance into its own key cache."""
    storage = instance.storage()
    dbs = {db_salt(p): p for p in needed_dbs(storage) if p.exists()}
    known = {}
    for cache in instance.key_files():
        known.update(load_keys(cache))
    missing = set(dbs) - known.keys()
    if not missing:
        return {}
    found = watch_keys(instance.pid, missing, seconds, progress=progress)
    if found:
        keys = load_keys(instance.key_cache)
        keys.update(found)
        save_keys(instance.key_cache, keys)
    return found


# ---------------------------------------------------------------------------
# Login trap (WeChat 4.1.13.29)
#
# The ``x'…'`` strings above no longer show up on 4.1.13: WeChat hands
# SQLCipher the passphrase as bytes, SQLCipher keeps it XOR-masked in its
# cipher context and wipes it (memset 0xff + free) right after deriving the
# page key on the first read.  So the key is caught in the act: a breakpoint
# in ``sqlcipher_cipher_ctx_key_derive`` just after the database salt has been
# read (r14 = codec ctx, rbx = cipher ctx: pass at +0x18, pass_sz at +0x4,
# salt buffer at ctx+0x48).  Every candidate is checked against page 1's HMAC
# before it is stored, so a wrong guess can never end up in the cache.

DERIVE_BREAK = 0x89C14D2
PASS_MASK = b"".join(v.to_bytes(8, "little") for v in (
    0x969CD51B2938ECB8, 0x7E43D7F9D854463F, 0x3C31D6CAA681CC1A, 0xAFD43832E7F5D07B))
_HEX_PASS = re.compile(rb"x'([0-9a-fA-F]{64})([0-9a-fA-F]{32})?'")


def verify_page(key: bytes, page: bytes) -> bool:
    """SQLCipher 4 (4096-byte pages, HMAC-SHA512): does ``key`` open this database's first page?"""
    import hashlib
    import hmac
    if len(key) != 32 or len(page) < 4096:
        return False
    mac_key = hashlib.pbkdf2_hmac("sha512", key, bytes(b ^ 0x3A for b in page[:16]), 2, 32)
    mac = hmac.new(mac_key, page[16:4096 - 64] + (1).to_bytes(4, "little"), hashlib.sha512).digest()
    return hmac.compare_digest(mac, page[4096 - 64:4096])


def key_from_pass(masked: bytes, page: bytes) -> tuple | None:
    """The page key behind a passphrase read from SQLCipher's context, once verified.

    Returns (how, key) or, when it was a real passphrase, (how, key, passphrase).
    """
    import hashlib
    plain = bytes(b ^ PASS_MASK[i & 31] for i, b in enumerate(masked))
    for label, candidate in (("plain", plain), ("masked", masked)):
        match = _HEX_PASS.fullmatch(candidate)
        tries = [(f"{label}-hex", bytes.fromhex(match.group(1).decode()))] if match else []
        if len(candidate) == 32:
            tries.append((f"{label}-raw", candidate))
        for how, key in tries:
            if verify_page(key, page):
                return how, key
    for label, candidate in (("plain", plain), ("masked", masked)):
        for rounds in (256000, 64000, 4000):
            key = hashlib.pbkdf2_hmac("sha512", candidate, page[:16], rounds, 32)
            if verify_page(key, page):
                return f"{label}-pbkdf2-{rounds}", key, candidate
    return None


def pass_file(cache: Path) -> Path:
    return Path(cache).with_name(Path(cache).name + ".pass")


def load_passphrases(cache: Path) -> list[bytes]:
    try:
        return [bytes.fromhex(line) for line in pass_file(cache).read_text().split() if line]
    except (OSError, ValueError):
        return []


def save_passphrase(cache: Path, passphrase: bytes) -> None:
    known = load_passphrases(cache)
    if passphrase in known:
        return
    path = pass_file(cache)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(p.hex() + "\n" for p in [*known, passphrase]))
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def derive_key(database: Path, cache: Path) -> str:
    """The x'key+salt' of a database from a kept passphrase (PBKDF2-SHA512, 256000), cached once verified."""
    import hashlib
    try:
        page = Path(database).read_bytes()[:4096]
    except OSError:
        return ""
    if len(page) < 4096:
        return ""
    for passphrase in load_passphrases(cache):
        key = hashlib.pbkdf2_hmac("sha512", passphrase, page[:16], 256000, 32)
        if verify_page(key, page):
            keys = load_keys(cache)
            keys[page[:16].hex()] = key.hex() + page[:16].hex()
            save_keys(cache, keys)
            return keys[page[:16].hex()]
    return ""


def store_key(instance, salt: bytes, key: bytes) -> None:
    keys = load_keys(instance.key_cache)
    keys[salt.hex()] = key.hex() + salt.hex()
    save_keys(instance.key_cache, keys)


class KeyTrap:
    """A gdb session holding the derive breakpoint on one client until stopped.

    While it is attached nothing else can ptrace the client, so it also runs
    button clicks for others (``request("click", …)``): the request is a file
    in the trap's directory plus SIGINT to gdb, answered between two stops.
    """

    def __init__(self, instance):
        from .instance import wxkit_home
        self.instance = instance
        self.dir = wxkit_home() / "traps" / instance.name
        self.child = None

    # -- discovery (any process) --------------------------------------------
    def gdb_pid(self) -> int | None:
        try:
            pid = int((self.dir / "gdb.pid").read_text())
            os.kill(pid, 0)
            return pid
        except (OSError, ValueError):
            return None

    def attached(self) -> bool:
        pid = self.gdb_pid()
        if not pid:
            return False
        try:
            target = self.instance.pid()
            status = Path(f"/proc/{target}/status").read_text()
        except (OSError, NativeError):
            return False
        return f"TracerPid:\t{pid}\n" in status

    # -- lifecycle ------------------------------------------------------------
    def start(self, click: dict | None = None, log_path: Path | None = None) -> None:
        import json
        import subprocess
        from .instance import WECHAT_EXE
        from .native import _base_address, _build_matches
        pid = self.instance.pid()
        if not _build_matches(pid):
            raise NativeError("这个微信版本的 Build ID 未验证；密钥断点只适用于 4.1.13.29")
        self.dir.mkdir(parents=True, exist_ok=True)
        for stale in self.dir.glob("*.json"):
            stale.unlink(missing_ok=True)
        here = Path(__file__).resolve().parent
        config = {"base": _base_address(pid), "out": str(self.instance.key_cache),
                  "storage": str(self.instance.data_root), "src": str(here.parent),
                  "dir": str(self.dir), "click": click}
        (self.dir / "config.json").write_text(json.dumps(config))
        commands = [
            "set pagination off", "set confirm off", "set debuginfod enabled off",
            "set auto-solib-add off", "set print thread-events off", "set sysroot /",
            f"file {WECHAT_EXE}", f"attach {pid}", "thread 1",
            f"source {here / '_gdb_ops.py'}", f"source {here / '_gdb_keys.py'}",
            f"python key_trap({str(self.dir / 'config.json')!r})", "detach", "quit",
        ]
        script = self.dir / "trap.gdb"
        script.write_text("\n".join(commands) + "\n")
        out = open(log_path or self.dir / "trap.log", "ab")
        self.child = subprocess.Popen(["gdb", "-nx", "-nh", "-batch", "-x", str(script)],
                                      stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        (self.dir / "gdb.pid").write_text(str(self.child.pid))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if (self.dir / "armed.json").exists():
                return
            if self.child.poll() is not None:
                break
            time.sleep(0.1)
        self.stop()
        raise NativeError("密钥断点没有挂上（gdb 没有返回）")

    def request(self, op: str, payload: dict | None = None, timeout: float = 20.0) -> dict:
        import json
        import signal as _signal
        pid = self.gdb_pid()
        if not pid:
            raise NativeError("密钥断点没有在运行")
        token = f"{os.getpid()}-{time.monotonic_ns()}"
        reply = self.dir / f"reply-{token}.json"
        tmp = self.dir / f".req-{token}"
        tmp.write_text(json.dumps({"op": op, "token": token, **(payload or {})}))
        tmp.replace(self.dir / f"req-{token}.json")
        os.kill(pid, _signal.SIGINT)
        deadline = time.monotonic() + timeout
        nudge = time.monotonic() + 2
        while time.monotonic() < deadline:
            if time.monotonic() > nudge and not reply.exists():
                # A SIGINT that lands while gdb runs the breakpoint handler can be lost.
                try:
                    os.kill(pid, _signal.SIGINT)
                except OSError:
                    pass
                nudge = time.monotonic() + 2
            if reply.exists():
                data = json.loads(reply.read_text())
                reply.unlink(missing_ok=True)
                return data
            if op == "stop" and not self.gdb_pid():
                return {"ok": True}
            time.sleep(0.05)
        raise NativeError(f"密钥断点没有响应 {op}")

    def stop(self) -> None:
        import signal as _signal
        pid = self.gdb_pid()
        if pid:
            try:
                self.request("stop", timeout=15)
            except NativeError:
                try:
                    os.kill(pid, _signal.SIGINT)
                except OSError:
                    pass
        if self.child is not None:
            try:
                self.child.wait(15)
            except Exception:
                self.child.kill()
            self.child = None
        (self.dir / "gdb.pid").unlink(missing_ok=True)


def trap_keys(instance, seconds: float = 300.0, click_labels=None, progress=print) -> list[str]:
    """Hold the derive breakpoint until the logged-in account has every needed key (or time is up).

    Arm it before the login happens (restart the client, or let it sit on the
    QR / "Log In" window); ``click_labels`` clicks e.g. "Log In" from inside the
    same gdb session so nothing can open a database before the trap is set.
    Returns the databases still missing a key.
    """
    trap = KeyTrap(instance)
    click = None
    if click_labels:
        from .native import WeChatNative
        live = [b for b in WeChatNative(instance).buttons()
                if b["label"] in click_labels and b["visible"] and b["enabled"]]
        if len(live) != 1:
            raise NativeError(f"需要恰好一个可点的按钮 {list(click_labels)}，找到 {len(live)} 个")
        click = {"button": live[0]["address"], "labels": list(click_labels)}
    trap.start(click)
    progress("密钥断点已挂上" + ("，已点击 " + click["labels"][0] if click else "") + "；等待登录")
    deadline = time.monotonic() + seconds
    lacking: list[str] = []
    try:
        while time.monotonic() < deadline:
            time.sleep(1.0)
            if not instance.logged_in():
                continue
            try:
                lacking = missing(instance)
            except (NativeError, OSError):
                continue
            if not lacking:
                time.sleep(3.0)       # let the message databases open too
                break
    finally:
        trap.stop()
    try:
        lacking = missing(instance)
    except (NativeError, OSError):
        lacking = lacking or ["(未登录)"]
    return lacking
