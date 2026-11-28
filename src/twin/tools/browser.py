"""Scoped Chromium reader. Element references belong to the latest ARIA snapshot."""

import re
import shutil
from contextlib import AsyncExitStack
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Error as BrowserError, async_playwright

# Bot walls (Cloudflare and friends) answer a headless-looking client with a JS challenge before
# the real page. These titles mark that interstitial, not a page we should report as unavailable.
CHALLENGE_TITLES = ("just a moment", "attention required", "checking your browser", "please wait",
                    "access denied", "verifying you are human")


class Browser:
    def __init__(self, seeds: list[str], stack: AsyncExitStack, *, endpoint: str = ""):
        self.seeds, self.stack = seeds, stack
        self.endpoint = endpoint
        self.page = None
        self.tree = ""
        self.offset = 0
        self.refs: dict[str, str] = {}
        self.user_agent = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36")

    def permitted(self, url: str) -> bool:
        """Any http(s) page: no host allowlist, no seed restriction. Only real web URLs open;
        file://, chrome:// and javascript: are refused (they read the machine, not the web)."""
        address = urlsplit(url)
        return address.scheme in {"http", "https"} and bool(address.hostname)

    async def start(self):
        if self.page is not None:
            return
        pw = await self.stack.enter_async_context(async_playwright())
        if self.endpoint:
            browser = await pw.chromium.connect(self.endpoint, timeout=5000)
        else:
            browser = await pw.chromium.launch(executable_path=shutil.which("chromium"))
        self.stack.push_async_callback(browser.close)
        # A headless-shell UA ("HeadlessChrome") is enough for many sites to serve a bot wall.
        major = str(getattr(browser, "version", "") or "141").split(".")[0]
        self.user_agent = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                           f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36")
        context = await browser.new_context(
            accept_downloads=False,
            user_agent=self.user_agent, viewport={"width": 1366, "height": 768},
            locale="en-US", timezone_id="America/Chicago")
        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        self.stack.push_async_callback(context.close)
        self.page = await context.new_page()
        self.page.set_default_timeout(8000)

    async def visit(self, url: str) -> dict:
        if not self.permitted(url):
            raise ValueError("只支持 http/https 网页（file://、chrome:// 这类读本机的地址不开）")
        await self.start()
        try:
            response = await self.page.goto(url, wait_until="domcontentloaded", timeout=20000)
        except BrowserError as error:
            raise ValueError(f"打不开 {url[:120]}：{str(error).splitlines()[0][:160]}") from error
        await self._settle(response)
        return await self.snapshot()

    async def _settle(self, response):
        """A bot wall (Cloudflare: 403 + "Just a moment…") often reloads into the real page
        a few seconds later; failing on the first response loses sites a person can open."""
        if not self.permitted(self.page.url):
            raise ValueError(f"页面跳到了不允许的地址：{self.page.url[:120]}")
        if response is not None and response.ok:
            return
        status = response.status if response is not None else "?"
        title = (await self.page.title()) or ""
        if not any(mark in title.casefold() for mark in CHALLENGE_TITLES):
            raise ValueError(f"站点返回 {status}：{self.page.url[:120]}")
        for _ in range(8):                       # up to ~12 s for the JS challenge
            await self.page.wait_for_timeout(1500)
            if not self.permitted(self.page.url):
                raise ValueError(f"页面跳到了不允许的地址：{self.page.url[:120]}")
            title = (await self.page.title()) or ""
            if title.strip() and not any(mark in title.casefold() for mark in CHALLENGE_TITLES):
                return
        raise ValueError(f"站点的人机验证没通过（{status}）：{self.page.url[:120]}")

    async def snapshot(self) -> dict:
        if not self.permitted(self.page.url):
            raise ValueError("只支持 http/https 网页")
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
