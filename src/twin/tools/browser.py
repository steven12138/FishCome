"""Scoped Chromium reader. Element references belong to the latest ARIA snapshot."""

import ipaddress
import re
import shutil
from contextlib import AsyncExitStack
from html import escape
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Error as BrowserError, async_playwright


class Browser:
    def __init__(self, seeds: list[str], stack: AsyncExitStack, *, endpoint: str = ""):
        self.seeds, self.stack = seeds, stack
        self.endpoint = endpoint
        self.hosts = {urlsplit(url).netloc.casefold() for url in seeds}
        self.page = None
        self.tree = ""
        self.offset = 0
        self.refs: dict[str, str] = {}

    def permitted(self, url: str) -> bool:
        """Any public web page; never localhost or private-network addresses."""
        address = urlsplit(url)
        host = (address.hostname or "").casefold()
        if address.scheme in {"https", "http"} and not address.username and self.seed_host(url):
            return True   # explicitly configured reading sites
        if (address.scheme not in {"https", "http"} or address.username or address.password or not host
                or host == "localhost" or host.endswith((".local", ".internal", ".lan", ".localhost"))):
            return False
        try:
            ip = ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            return True
        return ip.is_global

    def seed_host(self, url: str) -> bool:
        return urlsplit(url).netloc.casefold() in self.hosts

    async def start(self):
        if self.page is not None:
            return
        pw = await self.stack.enter_async_context(async_playwright())
        if self.endpoint:
            browser = await pw.chromium.connect(self.endpoint, timeout=5000)
        else:
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
        self.stack.push_async_callback(browser.close)
        context = await browser.new_context(accept_downloads=False, service_workers="block")
        self.stack.push_async_callback(context.close)
        await context.route_web_socket("**/*", lambda socket: socket.close())

        async def permit(route):
            req = route.request
            # Read anything public; submit (POST) only to the configured search sites.
            method_ok = req.method in {"GET", "HEAD"} or (req.method == "POST" and self.seed_host(req.url))
            if (not self.permitted(req.url) or not method_ok or
                    req.resource_type not in {"document", "stylesheet", "script", "xhr", "fetch"}):
                await route.abort()
                return
            # Inspect the redirect before Chromium can follow it outside the reading sites.
            try:
                response = await route.fetch(max_redirects=0, timeout=10000)
            except BrowserError:
                await route.abort()
                return
            try:
                redirect = response.headers.get("location", "")
                if 300 <= response.status < 400 and redirect:
                    destination = urljoin(req.url, redirect)
                    if req.resource_type != "document" or not self.permitted(destination):
                        await route.abort()
                        return
                    await route.fulfill(status=200, content_type="text/html",
                                        body=f'<meta http-equiv="refresh" content="0;url={escape(destination, quote=True)}">')
                else:
                    await route.fulfill(response=response)
            finally:
                try:
                    await response.dispose()
                except BrowserError:
                    pass   # browser already closed after the visit finished
        await context.route("**/*", permit)
        self.page = await context.new_page()
        self.page.set_default_timeout(8000)

    async def visit(self, url: str) -> dict:
        if not self.permitted(url):
            raise ValueError("link outside configured reading sites")
        await self.start()
        response = await self.page.goto(url, wait_until="domcontentloaded", timeout=15000)
        if not self.permitted(self.page.url) or (response and not response.ok):
            raise ValueError("page unavailable at configured site")
        return await self.snapshot()

    async def snapshot(self) -> dict:
        if not self.permitted(self.page.url):
            raise ValueError("page outside configured reading sites")
        self.tree = await self.page.locator("body").aria_snapshot(mode="ai")
        self.offset = 0
        return self.chunk()

    def chunk(self) -> dict:
        chunk = self.tree[self.offset:self.offset+6500]
        self.offset += len(chunk)
        self.refs = {ref: ("searchbox" if role in ("searchbox", "textbox", "combobox") else role)
                     for role, ref in re.findall(
                         r"- (link|button|searchbox|textbox|combobox)\b[^\n]*?\[ref=((?:f\d+)?e\d+)\]", chunk)}
        return {"url": self.page.url, "aria": chunk, "more": self.offset < len(self.tree)}

    async def follow(self, ref: str) -> dict:
        if self.refs.get(ref) != "link":
            raise ValueError("choose a link ref from the current snapshot")
        href = await self.page.locator(f"aria-ref={ref}").get_attribute("href")
        if not href:
            raise ValueError("link has no destination")
        return await self.visit(urljoin(self.page.url, href))

    async def interact(self, ref: str, query: str | None = None) -> dict:
        role = "button" if query is None else "searchbox"
        if self.refs.get(ref) != role:
            raise ValueError(f"choose a {role} ref from the current snapshot")
        locator = self.page.locator(f"aria-ref={ref}")
        if query is None:
            await locator.click()
        else:
            await locator.fill(query[:160])
            await locator.press("Enter")
        await self.page.wait_for_load_state("domcontentloaded")
        return await self.snapshot()
