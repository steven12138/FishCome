"""Local media for WeChat 4.x messages: images, stickers and videos as viewable files.

* Images live in ``msg/attach/<md5(chat)>/<YYYY-MM>/Img/<md5>{_h,,_t}.dat`` in the
  V2 container: a 15-byte header, the first ``aes_len`` bytes AES-128-ECB
  encrypted (PKCS#7), a plain middle part, and the last ``xor_len`` bytes XORed
  with one byte.  Both keys derive from the numeric code in the client's
  ``kvcomm/key_<code>_*`` file names: ``xor = code & 0xFF`` and
  ``aes = md5(f"{code}{wxid}")[:16]``.  A candidate is accepted only after it
  decrypts a real thumbnail into an image header, so nothing is guessed.
* Stickers carry ``cdnurl`` (plain file) / ``encrypturl`` + ``aeskey`` in their
  ``<emoji>`` XML.  The client downloads the same URL; the result is checked
  against the sticker's md5 before it is kept.
* Videos have ``msg/video/<YYYY-MM>/<md5>.mp4`` and ``<md5>_thumb.jpg``.

Everything decoded is cached under the given cache dir by md5, so a sticker seen a
hundred times is downloaded and described once.
"""

from __future__ import annotations

import base64
import hashlib
import html
import io
import logging
import re
import shutil
import struct
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

V1_MAGIC = b"\x07\x08V1\x08\x07"
V2_MAGIC = b"\x07\x08V2\x08\x07"
V1_KEY = b"cfcd208495d565ef"
IMAGE_MAGIC = (b"\xff\xd8\xff", b"\x89PNG", b"GIF8", b"RIFF", b"wxgf", b"BM")
MAX_SIDE = 1280
KEY_FILE = re.compile(r"^key_(?:reportnow_)?(\d+)_")


@dataclass(frozen=True)
class ImageKey:
    aes: bytes
    xor: int


def _aes_ecb_decrypt(key: bytes, data: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    return decryptor.update(data) + decryptor.finalize()


def _aes_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    return decryptor.update(data) + decryptor.finalize()


def _unpad(data: bytes) -> bytes:
    pad = data[-1] if data else 0
    if 1 <= pad <= 16 and data.endswith(bytes([pad]) * pad):
        return data[:-pad]
    return data


def looks_like_image(data: bytes) -> bool:
    return data.startswith(IMAGE_MAGIC)


def decrypt_dat(data: bytes, key: ImageKey | None) -> bytes:
    """Decode one WeChat image ``.dat`` (V1/V2 container, or the legacy whole-file XOR)."""
    if data[:6] in (V1_MAGIC, V2_MAGIC):
        if len(data) < 15:
            raise ValueError("truncated image container")
        aes_len, xor_len = struct.unpack("<II", data[6:14])
        aes_key = V1_KEY if data[:6] == V1_MAGIC else (key.aes if key else None)
        if aes_key is None:
            raise ValueError("no image key")
        body = data[15:]
        # PKCS#7 always pads, so a block-aligned length gains one full block.
        padded = aes_len + (16 - aes_len % 16)
        if padded + xor_len > len(body):
            padded = min(len(body) - xor_len, aes_len // 16 * 16 + 16)
        head = _unpad(_aes_ecb_decrypt(aes_key, body[:padded]))
        tail_start = len(body) - xor_len if xor_len else len(body)
        middle = body[padded:tail_start]
        xor = key.xor if key else 0
        tail = bytes(b ^ xor for b in body[tail_start:]) if xor_len else b""
        return head + middle + tail
    # Pre-4.0 files: the whole file XORed with one byte, recoverable from the JPEG/PNG/GIF header.
    for magic in (b"\xff\xd8\xff", b"\x89PN", b"GIF"):
        xor = data[0] ^ magic[0]
        if bytes(b ^ xor for b in data[:3]) == magic:
            return bytes(b ^ xor for b in data)
    raise ValueError("unknown image container")


def kvcomm_codes(storage: Path) -> list[int]:
    """Numeric codes from the client's kvcomm key file names (newest first)."""
    account_dir = storage.parent                     # .../xwechat_files/wxid_x_abcd
    roots = [account_dir.parent.parent / "home/.xwechat"]      # <data>/home is the client's $HOME
    if not roots[0].exists():
        roots.append(Path.home() / ".xwechat")
    found: dict[int, float] = {}
    for root in roots:
        for directory in (root / "net/kvcomm", root / "ilink/kvcomm"):
            try:
                entries = list(directory.iterdir())
            except OSError:
                continue
            for entry in entries:
                if match := KEY_FILE.match(entry.name):
                    try:
                        found[int(match[1])] = max(found.get(int(match[1]), 0), entry.stat().st_mtime)
                    except OSError:
                        continue
    return sorted(found, key=found.get, reverse=True)


def find_image_key(storage: Path, owner: str, sample: Path | None = None) -> ImageKey | None:
    """The image key, verified against a real V2 thumbnail when one exists."""
    attach = storage.parent / "msg/attach"
    if sample is None:
        try:
            newest = sorted(attach.glob("*/*/Img/*_t.dat"), key=lambda p: p.stat().st_mtime, reverse=True)
        except OSError:
            newest = []
        sample = newest[0] if newest else None
    head = b""
    if sample is not None:
        try:
            with sample.open("rb") as stream:
                head = stream.read(31)
        except OSError:
            head = b""
    for code in kvcomm_codes(storage):
        key = ImageKey(hashlib.md5(f"{code}{owner}".encode()).hexdigest()[:16].encode(), code & 0xFF)
        if head[:6] != V2_MAGIC:
            return key       # nothing to verify against yet; the decode itself is checked later
        if looks_like_image(_aes_ecb_decrypt(key.aes, head[15:31])):
            return key
    return None


def _month(ts_ms: int) -> str:
    return time.strftime("%Y-%m", time.localtime(ts_ms / 1000)) if ts_ms else ""


def image_files(storage: Path, chat: str, md5: str, ts_ms: int) -> list[Path]:
    """Existing ``.dat`` files for an image, best quality first (_h, plain, _t)."""
    folder = storage.parent / "msg/attach" / hashlib.md5(chat.encode()).hexdigest()
    months = [_month(ts_ms)] if ts_ms else []
    candidates = [folder / month / "Img" for month in months if month]
    result = []
    for suffix in ("_h", "", "_t"):
        for directory in candidates:
            path = directory / f"{md5}{suffix}.dat"
            if path.exists():
                result.append(path)
                break
        else:
            result.extend(folder.glob(f"*/Img/{md5}{suffix}.dat"))
    return result


def video_files(storage: Path, md5: str, ts_ms: int) -> tuple[Path | None, Path | None]:
    folder = storage.parent / "msg/video"
    month = _month(ts_ms)
    for directory in ([folder / month] if month else []) + sorted(folder.glob("*"), reverse=True):
        mp4, thumb = directory / f"{md5}.mp4", directory / f"{md5}_thumb.jpg"
        if mp4.exists() or thumb.exists():
            return (mp4 if mp4.exists() else None, thumb if thumb.exists() else None)
    return None, None


# ---------------------------------------------------------------------------
# Sticker XML


def _attr(xml: str, name: str) -> str:
    match = re.search(rf'\b{name}\s*=\s*"([^"]*)"', xml)
    return html.unescape(match.group(1)) if match else ""


@dataclass(frozen=True)
class StickerInfo:
    md5: str
    cdnurl: str = ""
    encrypturl: str = ""
    aeskey: str = ""
    desc: str = ""
    width: int = 0
    height: int = 0


def sticker_desc(raw: str) -> str:
    """The store sticker's caption; ``desc`` is base64 of small language/text records."""
    if not raw:
        return ""
    try:
        data = base64.b64decode(raw + "=" * (-len(raw) % 4), validate=False)
    except ValueError:
        return raw if not re.fullmatch(r"[A-Za-z0-9+/=]+", raw) else ""
    texts, index = [], 0
    while index < len(data):
        # length-delimited fields: tag, varint length, payload (nested once)
        tag = data[index]
        index += 1
        if tag & 7 != 2 or index >= len(data):
            break
        length = data[index]
        index += 1
        chunk = data[index:index + length]
        index += length
        try:
            text = chunk.decode()
            if text.isprintable():
                texts.append(text)
                continue
        except UnicodeDecodeError:
            pass
        inner = sticker_desc(base64.b64encode(chunk).decode())
        if inner:
            texts.append(inner)
    pairs = [t for t in texts if not re.fullmatch(r"(?:zh_cn|zh_tw|zh_hk|en|default|[a-z]{2}(?:_[a-z]{2})?)", t)]
    langs = {t: i for i, t in enumerate(texts)}
    if "zh_cn" in langs and langs["zh_cn"] + 1 < len(texts):
        return texts[langs["zh_cn"] + 1]
    return pairs[0] if pairs else ""


def parse_sticker(xml: str) -> StickerInfo | None:
    if "<emoji" not in xml:
        return None
    emoji = xml[xml.find("<emoji"):]
    emoji = emoji[:emoji.find(">") + 1]
    md5 = _attr(emoji, "md5").lower()
    if not re.fullmatch(r"[0-9a-f]{32}", md5):
        return None
    def number(name):
        try:
            return int(_attr(emoji, name) or 0)
        except ValueError:
            return 0
    return StickerInfo(md5, _attr(emoji, "cdnurl"), _attr(emoji, "encrypturl"), _attr(emoji, "aeskey"),
                       sticker_desc(_attr(emoji, "desc")), number("width"), number("height"))


# ---------------------------------------------------------------------------
# Normalizing to something a vision model reads


ANNEX_B = re.compile(rb"\x00\x00(?:\x00)?\x01")


def _wxgf_streams(data: bytes):
    """Find length-prefixed HEVC partitions, skipping the container bytes between them."""
    offset = max(8, data[4]) if len(data) > 4 else len(data)
    while match := ANNEX_B.search(data, offset):
        start = match.start()
        size = struct.unpack_from(">I", data, start - 4)[0]
        end = start + size
        offset = match.end()
        if size > len(match[0]) and end <= len(data):
            yield data[start:end]
            offset = end


def _hevc_still(stream: bytes) -> bytes | None:
    try:
        run = subprocess.run(["ffmpeg", "-v", "error", "-f", "hevc", "-i", "pipe:0", "-frames:v", "1",
                              "-f", "image2pipe", "-c:v", "png", "pipe:1"],
                             input=stream, capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return run.stdout if run.returncode == 0 and run.stdout.startswith(b"\x89PNG") else None


def _wxgf_frame(data: bytes):
    from itertools import islice
    from PIL import Image

    if not shutil.which("ffmpeg"):
        return None
    gray = None
    for stream in islice(_wxgf_streams(data), 4):
        if not (decoded := _hevc_still(stream)):
            continue
        with Image.open(io.BytesIO(decoded)) as frame:
            if frame.mode == "L":
                if gray is None:
                    gray = frame.copy()
                continue
            if gray is not None and gray.size == frame.size:
                rgba = frame.convert("RGBA")
                rgba.putalpha(gray)  # WXGF can put the monochrome alpha plane ahead of the actual picture.
                return rgba
            return frame.copy()
    if gray is not None:
        return gray
    # Older wrappers can still carry an ordinary Annex-B stream without partition lengths.
    if (start := ANNEX_B.search(data, 4)) and (decoded := _hevc_still(data[start.start():])):
        with Image.open(io.BytesIO(decoded)) as frame:
            return frame.copy()
    return None


def _white_preview(path: Path) -> bool:
    """Recognize the white JPEGs left by the old WXGF decoder."""
    from PIL import Image

    try:
        if path.stat().st_size > 32 * 1024:
            return False
        with Image.open(path) as image:
            return image.convert("RGB").getextrema() == ((255, 255),) * 3
    except OSError:
        return True


def to_viewable(data: bytes, max_side: int = MAX_SIDE, frames: int = 4) -> bytes:
    """JPEG no larger than ``max_side``; animations become a strip of a few frames."""
    from PIL import Image, ImageSequence

    if data.startswith(b"wxgf"):
        image = _wxgf_frame(data)
        if image is None:
            raise ValueError("wxgf image needs ffmpeg")
    else:
        image = Image.open(io.BytesIO(data))
    count = getattr(image, "n_frames", 1)
    if count > 1 and frames > 1:
        picks = sorted({round(i * (count - 1) / (frames - 1)) for i in range(frames)})
        tiles = []
        for index, frame in enumerate(ImageSequence.Iterator(image)):
            if index in picks:
                tiles.append(frame.convert("RGBA"))
        side = max_side // max(1, len(tiles))
        for tile in tiles:
            tile.thumbnail((side, side))
        width = sum(t.width for t in tiles) + 8 * (len(tiles) - 1)
        strip = Image.new("RGB", (width, max(t.height for t in tiles)), "white")
        x = 0
        for tile in tiles:
            strip.paste(tile, (x, 0), tile)
            x += tile.width + 8
        image = strip
    else:
        if image.mode in ("RGBA", "LA", "P"):
            rgba = image.convert("RGBA")
            image = Image.new("RGB", rgba.size, "white")
            image.paste(rgba, mask=rgba.split()[3])
        else:
            image = image.convert("RGB")
        image.thumbnail((max_side, max_side))
    out = io.BytesIO()
    image.save(out, "JPEG", quality=85)
    return out.getvalue()


def video_strip(mp4: Path, frames: int = 4) -> bytes | None:
    """A few evenly spaced frames of a local video, side by side."""
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return None
    try:
        duration = float(subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(mp4)],
            capture_output=True, text=True, timeout=10).stdout.strip() or 0)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if duration <= 0:
        return None
    from PIL import Image
    tiles = []
    for i in range(frames):
        at = duration * (i + 0.5) / frames
        try:
            run = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{at:.2f}", "-i", str(mp4), "-frames:v", "1",
                                  "-f", "image2", "-c:v", "mjpeg", "pipe:1"], capture_output=True, timeout=20)
        except (OSError, subprocess.SubprocessError):
            continue
        if run.returncode == 0 and run.stdout:
            tile = Image.open(io.BytesIO(run.stdout)).convert("RGB")
            tile.thumbnail((MAX_SIDE // frames * 2, MAX_SIDE // frames * 2))
            tiles.append(tile)
    if not tiles:
        return None
    strip = Image.new("RGB", (sum(t.width for t in tiles) + 8 * (len(tiles) - 1), max(t.height for t in tiles)),
                      "white")
    x = 0
    for tile in tiles:
        strip.paste(tile, (x, 0))
        x += tile.width + 8
    out = io.BytesIO()
    strip.save(out, "JPEG", quality=80)
    return out.getvalue()


# ---------------------------------------------------------------------------
# Resolver


class MediaStore:
    """Turns native media references into local JPEG files under ``data/media``."""

    def __init__(self, storage: Path, owner: str, cache_dir: Path, fetch=None):
        self.storage = storage
        self.owner = owner
        self.cache = cache_dir
        self._key: ImageKey | None = None
        self._key_checked = 0.0
        self.fetch = fetch or _http_get

    def image_key(self, sample: Path | None = None) -> ImageKey | None:
        # The client renames its kvcomm key files every hour; a miss is retried soon.
        if self._key is None and time.time() - self._key_checked > 5:
            self._key_checked = time.time()
            self._key = find_image_key(self.storage, self.owner, sample)
        return self._key

    def _out(self, name: str) -> Path:
        self.cache.mkdir(parents=True, exist_ok=True)
        return self.cache / name

    def _write_still(self, path: Path, raw: bytes) -> Path:
        if raw.startswith(b"wxgf"):
            path = path.with_stem(path.stem + "_w")
        decoded = to_viewable(raw)
        with tempfile.NamedTemporaryFile(dir=self.cache, delete=False) as stream:
            tmp = Path(stream.name)
            try:
                stream.write(decoded)
                stream.flush()
                tmp.replace(path)
            finally:
                tmp.unlink(missing_ok=True)
        return path

    def image(self, chat: str, md5: str, ts_ms: int, wait: float = 0.0) -> tuple[Path | None, str]:
        """(jpeg, quality) where quality is "hd", "normal" or "thumb"."""
        deadline = time.monotonic() + wait
        while True:
            files = image_files(self.storage, chat, md5, ts_ms)
            # The client fetches the full picture right after the thumbnail arrives.
            if any(not f.stem.endswith("_t") for f in files) or time.monotonic() >= deadline:
                break
            time.sleep(0.5)
        for path in files:
            quality = "hd" if path.stem.endswith("_h") else "thumb" if path.stem.endswith("_t") else "normal"
            out = self._out(f"{md5}{'' if quality != 'thumb' else '_t'}.jpg")
            corrected = out.with_stem(out.stem + "_w")
            if corrected.is_file():
                return corrected, quality
            if out.is_file() and not _white_preview(out):
                return out, quality
            try:
                raw = decrypt_dat(path.read_bytes(), self.image_key(path))
                if not looks_like_image(raw):
                    # A stale key (account switch) fails here; look it up again next time.
                    self._key, self._key_checked = None, 0.0
                    raise ValueError("decrypted bytes are not an image")
                return self._write_still(out, raw), quality
            except (OSError, ValueError) as error:
                log.warning("微信图片解码失败 %s: %s", path.name, error)
        return None, ""

    def image_original(self, chat: str, md5: str, ts_ms: int, quality: str = "hd") -> tuple[bytes | None, str]:
        """The decrypted original bytes (no resize). ``quality``: hd (best available) | normal | thumb."""
        files = image_files(self.storage, chat, md5, ts_ms)
        rank = {"hd": ("_h", "", "_t"), "normal": ("", "_h", "_t"), "thumb": ("_t", "", "_h")}[quality]

        def kind(path: Path) -> str:
            return "_h" if path.stem.endswith("_h") else "_t" if path.stem.endswith("_t") else ""
        for suffix in rank:
            for path in files:
                if kind(path) != suffix:
                    continue
                try:
                    raw = decrypt_dat(path.read_bytes(), self.image_key(path))
                except (OSError, ValueError):
                    continue
                if looks_like_image(raw):
                    return raw, {"_h": "hd", "": "normal", "_t": "thumb"}[suffix]
        return None, ""

    def sticker(self, info: StickerInfo, download: bool = True) -> Path | None:
        """The sticker as a local JPEG. Only with ``download`` is WeChat's CDN asked for it."""
        out = self._out(f"{info.md5}.jpg")
        corrected = out.with_stem(out.stem + "_w")
        if corrected.is_file():
            return corrected
        if out.is_file() and (not download or not _white_preview(out)):
            return out
        if not download:
            return None
        raw = None
        if info.cdnurl:
            data = self.fetch(info.cdnurl)
            if data and hashlib.md5(data).hexdigest() == info.md5:
                raw = data
        if raw is None and info.encrypturl and re.fullmatch(r"[0-9a-fA-F]{32}", info.aeskey or ""):
            data = self.fetch(info.encrypturl)
            if data and len(data) % 16 == 0:
                key = bytes.fromhex(info.aeskey)
                plain = _unpad(_aes_cbc_decrypt(key, key, data))
                if hashlib.md5(plain).hexdigest() == info.md5 or looks_like_image(plain):
                    raw = plain
        if raw is None:
            return None
        self._keep_original(info.md5, raw)
        try:
            return self._write_still(out, raw)
        except (OSError, ValueError) as error:
            log.warning("微信表情解码失败 %s: %s", info.md5, error)
            return None

    def _keep_original(self, md5: str, raw: bytes):
        """The sticker file as it came (animated GIF/PNG/WebP), for sending it again as itself."""
        ext = (".gif" if raw.startswith(b"GIF8") else ".png" if raw.startswith(b"\x89PNG") else
               ".webp" if raw[8:12] == b"WEBP" else ".jpg" if raw.startswith(b"\xff\xd8") else "")
        if not ext:
            return          # wxgf etc.: no file WeChat would take back as a picture
        try:
            path = self._out(f"{md5}_orig{ext}")
            if not path.exists():
                path.write_bytes(raw)
        except OSError as error:
            log.info("表情原件保存失败 %s: %s", md5, error)

    def sticker_original(self, md5: str) -> Path | None:
        for ext in (".gif", ".png", ".webp", ".jpg"):
            path = self.cache / f"{md5}_orig{ext}"
            if path.is_file():
                return path
        return None

    def video(self, md5: str, ts_ms: int) -> Path | None:
        out = self._out(f"{md5}_v.jpg")
        if out.exists():
            return out
        mp4, thumb = video_files(self.storage, md5, ts_ms)
        data = video_strip(mp4) if mp4 else None
        if data is None and thumb:
            try:
                data = to_viewable(thumb.read_bytes())
            except (OSError, ValueError):
                data = None
        if data is None:
            return None
        out.write_bytes(data)
        return out


def _http_get(url: str) -> bytes | None:
    import httpx
    if not url.startswith(("http://", "https://")):
        return None
    try:
        response = httpx.get(url, timeout=15, follow_redirects=True,
                             headers={"User-Agent": "Mozilla/5.0"})
    except httpx.HTTPError as error:
        log.warning("表情下载失败: %s", error)
        return None
    if response.status_code != 200 or len(response.content) > 20 * 1024 * 1024:
        return None
    return response.content
