"""Semantic recall: a small local embedding model next to the n-gram match.

The n-gram score finds memories that share words with the cue; it misses the same thing said
differently ("不要加括号" vs "别带动作描写").  A local ONNX model (fastembed, no torch, no API)
embeds memory texts once; vectors live in SQLite and in one in-memory matrix per kind.

Nothing here blocks the event loop: the model loads and embeds in a worker thread.  Until it
has loaded (or when fastembed is missing / switched off) `similarity` returns {} and recall is
lexical only, exactly as before.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
from pathlib import Path

log = logging.getLogger(__name__)

# bge-small-zh puts unrelated short Chinese lines around 0.3–0.45 cosine and paraphrases from
# about 0.55 up: rescale so 0 means "no semantic link" and 1 "same meaning".
FLOOR, SPAN = 0.45, 0.40
THREADS = 4     # a few hundred short lines at a time: more cores only add wake-up overhead


def _hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


class Embedder:
    def __init__(self, store, model: str, cache_dir: Path, enabled: bool = True):
        self.store = store
        self.model_name = model
        self.cache_dir = cache_dir
        self.enabled = enabled
        self.model = None
        self.failed = ""
        self._lock = threading.Lock()
        self._matrix: dict[str, tuple[list[str], object]] = {}   # kind -> (refs, normalized matrix)
        self._busy = False
        with store.db:
            store.db.execute("CREATE TABLE IF NOT EXISTS focus_vectors (kind TEXT, ref TEXT, hash TEXT, vec BLOB, "
                             "PRIMARY KEY (kind, ref))")

    @property
    def ready(self) -> bool:
        return self.model is not None

    # -- model ------------------------------------------------------------------------------
    def _load(self):
        if self.model is not None or self.failed or not self.enabled:
            return
        try:
            import onnxruntime as ort
            from fastembed import TextEmbedding
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            # onnxruntime's worker threads busy-spin between runs by default: with one pool per
            # physical core that kept 13 threads at ~40% each (fans on) while the bridge sat idle.
            # fastembed doesn't expose the switch, so hand it SessionOptions with spinning off.
            original = ort.SessionOptions

            def quiet():
                so = original()
                so.add_session_config_entry("session.intra_op.allow_spinning", "0")
                so.add_session_config_entry("session.inter_op.allow_spinning", "0")
                return so
            ort.SessionOptions = quiet
            try:
                self.model = TextEmbedding(self.model_name, cache_dir=str(self.cache_dir), threads=THREADS)
            finally:
                ort.SessionOptions = original
            log.info("embeddings ready: %s", self.model_name)
        except Exception as error:      # missing package, no network for the first download, bad name
            self.failed = f"{type(error).__name__}: {error}"[:300]
            log.warning("embeddings off (%s); recall stays lexical", self.failed)

    def _encode(self, texts: list[str], wait: float = -1):
        """wait < 0: block (worker thread); otherwise give up after `wait` seconds (event loop)."""
        import numpy as np
        if not self._lock.acquire(timeout=wait):
            raise TimeoutError("embedder busy")
        try:
            vectors = np.array(list(self.model.embed(texts)), dtype=np.float32)
        finally:
            self._lock.release()
        norms = np.linalg.norm(vectors, axis=1, keepdims=True)
        return vectors / np.maximum(norms, 1e-6)

    # -- keeping vectors in step with the texts --------------------------------------------------
    async def sync(self, kind: str, rows: list[tuple[str, str]]):
        """rows = (ref, text) of everything of this kind that should be searchable."""
        if not self.enabled or self.failed or self._busy:
            return
        self._busy = True
        try:
            await self._sync(kind, rows)
        except Exception:
            log.exception("embedding sync failed (%s)", kind)
        finally:
            self._busy = False

    async def _sync(self, kind: str, rows: list[tuple[str, str]]):
        """SQLite stays on the event-loop thread (the connection is bound to it); only loading
        the model and encoding run in a worker thread."""
        import numpy as np
        if self.model is None:
            await asyncio.to_thread(self._load)
            if self.model is None:
                return
        have = {ref: h for ref, h in self.store.db.execute("SELECT ref, hash FROM focus_vectors WHERE kind=?", (kind,))}
        todo = [(ref, text) for ref, text in rows if text and have.get(ref) != _hash(text)]
        for start in range(0, len(todo), 64):
            chunk = todo[start:start + 64]
            vectors = await asyncio.to_thread(self._encode, [text[:512] for _, text in chunk])
            with self.store.db:
                self.store.db.executemany(
                    "INSERT OR REPLACE INTO focus_vectors VALUES (?,?,?,?)",
                    [(kind, ref, _hash(text), vec.tobytes()) for (ref, text), vec in zip(chunk, vectors)])
        keep = {ref for ref, _ in rows}
        gone = [ref for ref in have if ref not in keep]
        if gone:
            with self.store.db:
                self.store.db.executemany("DELETE FROM focus_vectors WHERE kind=? AND ref=?", [(kind, r) for r in gone])
        loaded = self.store.db.execute("SELECT ref, vec FROM focus_vectors WHERE kind=?", (kind,)).fetchall()
        if loaded:
            matrix = np.stack([np.frombuffer(vec, dtype=np.float32) for _, vec in loaded])
            self._matrix[kind] = ([ref for ref, _ in loaded], matrix)
        else:
            self._matrix.pop(kind, None)

    # -- ad-hoc scoring (search results etc.) ------------------------------------------------------
    async def score(self, query: str, texts: list[str]) -> list[float] | None:
        """Semantic closeness of each text to the query in [0, 1], encoded in a worker thread;
        None when the model isn't loaded (callers fall back to words)."""
        if self.model is None or not texts:
            return None
        try:
            vectors = await asyncio.to_thread(self._encode, [query[:512]] + [t[:512] for t in texts])
        except Exception as error:
            log.info("ad-hoc embedding failed: %s", error)
            return None
        sims = (vectors[1:] @ vectors[0]).tolist()
        return [max(0.0, min(1.0, (s - FLOOR) / SPAN)) for s in sims]

    # -- query --------------------------------------------------------------------------------
    def similarity(self, kind: str, text: str) -> dict[str, float]:
        """ref -> semantic closeness in [0, 1]; {} when the model or vectors aren't there yet."""
        if self.model is None or not text.strip() or kind not in self._matrix:
            return {}
        refs, matrix = self._matrix[kind]
        try:
            query = self._encode([text[-512:]], wait=0.15)[0]   # never stall the loop behind a batch
        except Exception as error:
            log.info("query embedding failed: %s", error)
            return {}
        scores = matrix @ query
        out = {}
        for ref, cos in zip(refs, scores.tolist()):
            value = (cos - FLOOR) / SPAN
            if value > 0:
                out[ref] = min(1.0, value)
        return out
