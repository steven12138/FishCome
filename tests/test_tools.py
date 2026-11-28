import json
import re
import threading
from contextlib import AsyncExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from twin.config import ExplorationConfig
from twin.tools import python
from twin.tools.browser import Browser
from twin.tools.runner import explore


@pytest.fixture
def site():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            html = ('<h1>Stars</h1><a href="/moon">Moon facts</a>'
                    '<button onclick="this.textContent=\'Expanded\'">Details</button>'
                    '<form action="/results"><input type="search" name="q"></form>')
            if self.path.startswith("/moon"):
                html = '<h1>Moon</h1><p>A lunar day is longer than an Earth day.</p>'
            if self.path.startswith("/results"):
                html = '<h1>Search results</h1>'
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html.encode())

        def log_message(self, *args):
            pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=http.serve_forever, daemon=True)
    worker.start()
    yield f"http://127.0.0.1:{http.server_port}/"
    http.shutdown()
    http.server_close()
    worker.join()


async def test_real_accessibility_browser(site):
    async with AsyncExitStack() as stack:
        b = Browser([site], stack)
        assert b.permitted("https://www.cars.com/")          # no host allowlist
        assert b.permitted("http://192.168.1.10/")           # any http(s) target
        assert not b.permitted("file:///etc/passwd")         # but not local files
        first = await b.visit(site)
        assert "Moon facts" in first["aria"]
        button = next(ref for ref, role in b.refs.items() if role == "button")
        assert "Expanded" in (await b.interact(button))["aria"]
        search = next(ref for ref, role in b.refs.items() if role == "searchbox")
        assert "Search results" in (await b.interact(search, "moon"))["aria"]
        await b.visit(site)
        link = next(ref for ref, role in b.refs.items() if role == "link")
        assert "lunar day" in (await b.follow(link))["aria"]
        with pytest.raises(ValueError):
            await b.follow(link)
        with pytest.raises(ValueError):
            await b.visit("file:///etc/passwd")


async def test_explorer_requires_observed_evidence(site):
    class Reader:
        async def complete(self, system, prompt):
            scene = json.loads(prompt)
            history = scene["history"]
            if not history:
                return json.dumps({"tool": "open", "arg": site})
            last = history[-1]
            if last.get("tool") == "open":
                ref = re.search(r'link "Moon facts" \[ref=(e\d+)', last["result"]["aria"])[1]
                return json.dumps({"tool": "follow", "arg": ref})
            quote = "invented" if last.get("tool") == "follow" else "A lunar day is longer than an Earth day."
            return json.dumps({"tool": "finish", "source": site + "moon", "quote": quote,
                               "next_question": "How long?"})

    trace = []
    finding = await explore(Reader(), ExplorationConfig(start_urls=[site]), "Moon", trace=trace.append)
    assert trace == ["open", "follow", "finish", "finish"]
    assert finding.source == site + "moon" and finding.next_question == "How long?"


@pytest.mark.skipif(not python.available(), reason="requires a Linux bubblewrap sandbox")
async def test_isolated_python_tool(tmp_path):
    secret = tmp_path / "private"
    secret.write_text("test")
    code = f"from pathlib import Path\nprint(sum(range(11)), Path({str(secret)!r}).exists())"
    assert (await python.evaluate(code)).strip() == "55 False"


async def test_tool_budget_terminates_malformed_calls():
    class Broken:
        calls = 0
        async def complete(self, system, prompt):
            self.calls += 1
            return '{"tool": "invented"}'
    llm = Broken()
    assert await explore(llm, ExplorationConfig(max_steps=2), "test") is None
    assert llm.calls == 3
