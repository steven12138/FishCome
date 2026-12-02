import asyncio
from types import SimpleNamespace

import pytest

from twin.openai_api import Bridge
from wxkit import launcher, native
from wxkit.errors import NativeError


@pytest.mark.asyncio
async def test_vnc_starts_only_for_a_console_session(monkeypatch):
    started = []
    stopped = []

    def start(screen):
        started.append((screen.display, screen.vnc_port, screen.novnc_port))
        screen.procs = [SimpleNamespace(poll=lambda: None)]

    monkeypatch.setattr(launcher.VirtualScreen, "start_vnc", start)
    monkeypatch.setattr(launcher.VirtualScreen, "stop_vnc", lambda screen: stopped.append(screen.display))
    box = SimpleNamespace(
        status=lambda: {"running": True, "display": "virtual", "x_display": ":90"},
        config=lambda: SimpleNamespace(screen="1280x860", vnc_port=5900, novnc_port=6080,
                                       vnc_listen="127.0.0.1"),
    )
    bridge = Bridge.__new__(Bridge)
    bridge._vnc = None
    bridge._vnc_deadline = 0.0
    bridge._vnc_lock = asyncio.Lock()
    bridge._vnc_expiry = None

    assert not started
    await bridge._start_vnc(box)
    assert started == [(":90", 5900, 6080)]
    await bridge._start_vnc(box)
    assert len(started) == 1
    await bridge._stop_vnc()
    assert stopped == [":90"]


def test_sqlcipher_missing_binary_reports_cause(tmp_path, monkeypatch):
    monkeypatch.setattr(native, "lookup", lambda database, caches: "00")

    def missing(*args, **kwargs):
        raise FileNotFoundError("sqlcipher not found")

    monkeypatch.setattr(native.subprocess, "run", missing)
    with pytest.raises(NativeError, match="sqlcipher not found"):
        native.sqlcipher(tmp_path / "session.db", "SELECT 1")


def test_sqlcipher_uses_read_only_uri(tmp_path, monkeypatch):
    monkeypatch.setattr(native, "lookup", lambda database, caches: "00")
    captured = {}

    def run(command, **kwargs):
        captured["command"] = command
        captured["input"] = kwargs["input"]
        return SimpleNamespace(returncode=0, stdout="ok\n42\n", stderr="")

    monkeypatch.setattr(native.subprocess, "run", run)
    assert native.sqlcipher(tmp_path / "session.db", "SELECT 42") == ["42"]
    assert captured["command"][-1] == (tmp_path / "session.db").as_uri() + "?mode=ro"
    assert "-readonly" not in captured["command"]
    assert "PRAGMA query_only=ON" in captured["input"]
