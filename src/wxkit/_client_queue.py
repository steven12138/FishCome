"""Serialize operations that use one WeChat client's shared chat view."""

import fcntl
import threading
from collections import deque
from contextlib import contextmanager
from functools import wraps
from pathlib import Path


class ClientQueue:
    def __init__(self, path: Path):
        self.path = path
        self._ready = threading.Condition()
        self._waiting: deque[object] = deque()
        self._owner: int | None = None

    @contextmanager
    def turn(self):
        thread = threading.get_ident()
        with self._ready:
            nested = self._owner == thread
            if not nested:
                ticket = object()
                self._waiting.append(ticket)
                try:
                    self._ready.wait_for(lambda: self._owner is None and self._waiting[0] is ticket)
                    self._owner = thread
                finally:
                    self._waiting.remove(ticket)
                    self._ready.notify_all()
        if nested:
            yield
            return

        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with self.path.open("a") as lock:
                # The in-process queue is FIFO. flock also excludes other wxkit
                # processes, including direct CLI calls and another bridge.
                fcntl.flock(lock, fcntl.LOCK_EX)
                yield
        finally:
            with self._ready:
                self._owner = None
                self._ready.notify_all()


_queues: dict[Path, ClientQueue] = {}
_registry = threading.Lock()


def client_queue(path: Path) -> ClientQueue:
    path = path.resolve()
    with _registry:
        if path not in _queues:
            _queues[path] = ClientQueue(path)
        return _queues[path]


def queued(method):
    @wraps(method)
    def run(self, *args, **kwargs):
        with self._client_queue.turn():
            return method(self, *args, **kwargs)

    return run
