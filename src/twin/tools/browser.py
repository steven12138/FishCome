"""Scoped Chromium reader. Element references belong to the latest ARIA snapshot.

With a browser container (endpoint), every Browser opens its page in one long-lived shared context:
no reconnect per call, and cookies stay — including the owner's Firefox logins when configured
(`[exploration] firefox_cookies`), refreshed when the Firefox cookie store changes.
"""

import asyncio
import logging
import re
import shutil
import time
from contextlib import AsyncExitStack
from urllib.parse import quote_plus, urljoin, urlsplit

from playwright.async_api import Error as BrowserError, async_playwright

# Bot walls (Cloudflare and friends) answer a headless-looking client with a JS challenge before
# the real page. These titles mark that interstitial, not a page we should report as unavailable.
CHALLENGE_TITLES = ("just a moment", "attention required", "checking your browser", "please wait",
                    "access denied", "verifying you are human")
log = logging.getLogger(__name__)
COOKIES = {"enabled": False, "profile": ""}      # set by configure()


def configure(cfg) -> None:
    COOKIES["enabled"] = bool(getattr(cfg.exploration, "firefox_cookies", False))
    COOKIES["profile"] = str(getattr(cfg.exploration, "firefox_profile", "") or "")


class _Shared:
    """One playwright connection + one browser context per endpoint, for the whole process."""
    lock: asyncio.Lock | None = None
    endpoint = ""
    playwright = None
    browser = None
    context = None
    user_agent = ""
    cookies_from = 0.0     # mtime of the Firefox cookie store last loaded
    cookies_checked = 0.0
    cookie_count = 0

    @classmethod
    async def context_for(cls, endpoint: str):
        if cls.lock is None:
            cls.lock = asyncio.Lock()
        async with cls.lock:
            alive = cls.browser is not None and cls.browser.is_connected() and cls.endpoint == endpoint
            if not alive:
                await cls._drop()
                cls.playwright = await async_playwright().start()
                cls.browser = await cls.playwright.chromium.connect(endpoint, timeout=5000)
                cls.endpoint = endpoint
                major = str(getattr(cls.browser, "version", "") or "141").split(".")[0]
                cls.user_agent = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                                  f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36")
                cls.context = await cls.browser.new_context(
                    accept_downloads=False, user_agent=cls.user_agent, viewport={"width": 1366, "height": 900},
                    locale="zh-CN", timezone_id="America/Chicago")
                await cls.context.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
                cls.cookies_from = cls.cookies_checked = 0.0
            await cls._refresh_cookies()
            return cls.context

    @classmethod
    async def _refresh_cookies(cls):
        if not COOKIES["enabled"] or time.time() - cls.cookies_checked < 60:
            return
        cls.cookies_checked = time.time()
        from . import firefox
        try:
            profile = firefox.profile_dir(COOKIES["profile"])
            if profile is None:
                log.warning("firefox cookies on, but no Firefox profile with cookies.sqlite found")
                return
            changed = firefox.changed_at(profile)
            if changed <= cls.cookies_from:
                return
            jar = await asyncio.to_thread(firefox.cookies, profile)
            added = 0
            for start in range(0, len(jar), 200):        # one bad cookie must not sink the rest
                chunk = jar[start:start + 200]
                try:
                    await cls.context.add_cookies(chunk)
                    added += len(chunk)
                except BrowserError:
                    for cookie in chunk:
                        try:
                            await cls.context.add_cookies([cookie])
                            added += 1
                        except BrowserError:
                            pass
            cls.cookies_from, cls.cookie_count = changed, added
            log.info("browser: %d cookies from Firefox profile %s", added, profile.name)
        except Exception as error:
            log.warning("loading Firefox cookies failed: %s", error)

    @classmethod
    async def _drop(cls):
        for closer in (getattr(cls.context, "close", None), getattr(cls.browser, "close", None),
                       getattr(cls.playwright, "stop", None)):
            if closer is not None:
                try:
                    await closer()
                except Exception:
                    pass
        cls.playwright = cls.browser = cls.context = None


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
        if self.endpoint:
            # Shared, long-lived context: this Browser only owns its page.
            context = await _Shared.context_for(self.endpoint)
            self.user_agent = _Shared.user_agent
            self.page = await context.new_page()
            self.page.set_default_timeout(8000)
            self.stack.push_async_callback(self.page.close)
            return
        pw = await self.stack.enter_async_context(async_playwright())   # no container: a local Chromium per use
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
        if (await self.page.title()).strip().casefold().startswith("loading"):
            try:
                await self.page.wait_for_function("!document.title.trim().toLowerCase().startsWith('loading')", timeout=6000)
            except BrowserError:
                pass
        return await self.snapshot()

    async def read(self, url: str) -> dict:
        """Return the rendered page as evidence without asking a model to pick a quote."""
        await self.visit(url)
        try:
            await self.page.wait_for_load_state("networkidle", timeout=5500)
        except BrowserError:
            pass  # long-lived analytics requests need not block reading
        await self.page.wait_for_timeout(600)
        text = await self.page.evaluate("""() => {
            const region = [...document.querySelectorAll('main, article, [role=main]')]
                .map(node => node.innerText.trim()).sort((a, b) => b.length - a.length)[0];
            const body = document.body.innerText.trim();
            return region?.length >= body.length * 0.6 ? region : body;
        }""")
        if len(re.sub(r"\s+", "", text)) < 30:
            raise ValueError("浏览器打开了网页，页面正文仍未加载")
        return {"source": self.page.url, "title": await self.page.title(), "page_text": text[:7000]}

    async def search_public(self, query: str) -> list[dict]:
        """Results from a real Bing page (cn.bing.com covers Chinese sites well), with the snippet
        and date line so a result can be judged before opening it."""
        await self.visit(f"https://cn.bing.com/search?q={quote_plus(query[:400])}&ensearch=0")
        return await self.page.evaluate("""() => [...document.querySelectorAll('#b_results .b_algo')].slice(0, 8)
            .map(item => {
                const link = item.querySelector('h2 a');
                const caption = item.querySelector('.b_caption p, .b_lineclamp2, .b_lineclamp3, p');
                return link ? {title: link.textContent.trim(), url: link.href,
                               snippet: caption ? caption.textContent.trim().slice(0, 300) : ''} : null;
            })
            .filter(result => result && result.title && /^https?:/.test(result.url))""")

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

    # -- browser-use style: numbered interactive elements + visible text, acted on by index ------------
    ELEMENTS_JS = """(max) => {
        const sel = 'a[href], button, input:not([type=hidden]), textarea, select, summary, [role=button], [role=link],'
                  + ' [role=tab], [role=menuitem], [role=checkbox], [role=option], [role=switch], [contenteditable=""],'
                  + ' [contenteditable=true], [onclick]';
        document.querySelectorAll('[data-twin-idx]').forEach(e => e.removeAttribute('data-twin-idx'));
        const vh = window.innerHeight, out = [];
        let i = 0;
        for (const el of document.querySelectorAll(sel)) {
            const r = el.getBoundingClientRect();
            if (r.width < 2 || r.height < 2 || r.bottom < -vh * 0.3 || r.top > vh * 2) continue;
            const st = getComputedStyle(el);
            if (st.visibility === 'hidden' || st.display === 'none' || Number(st.opacity) === 0) continue;
            el.setAttribute('data-twin-idx', String(i));
            const tag = el.tagName.toLowerCase();
            const label = (el.getAttribute('aria-label') || el.innerText || el.value || el.getAttribute('placeholder')
                           || el.getAttribute('title') || el.getAttribute('alt') || '').trim().replace(/\\s+/g, ' ').slice(0, 70);
            const kind = el.getAttribute('type') || el.getAttribute('role') || '';
            out.push({i, tag, kind, label, href: tag === 'a' ? (el.href || '').slice(0, 90) : '', below: r.top > vh});
            if (++i >= max) break;
        }
        const main = [...document.querySelectorAll('main, article, [role=main]')]
            .sort((a, b) => b.innerText.length - a.innerText.length)[0] || document.body;
        const text = main.innerText || '';
        const h = document.documentElement.scrollHeight;
        const at = Math.floor(text.length * (window.scrollY / Math.max(1, h)));
        return {elements: out, text: text.slice(Math.max(0, at - 200), at + 1400), scrollY: window.scrollY,
                height: h, vh};
    }"""

    async def state(self, max_elements: int = 70) -> dict:
        """What a person sees: url, title, how much page is above/below, the clickable/typeable
        things numbered [i], and the text around the current scroll position."""
        if self.page is None:
            raise ValueError("还没打开网页：先 open")
        data = await self.page.evaluate(self.ELEMENTS_JS, max_elements)
        lines = []
        for e in data["elements"]:
            kind = f" {e['kind']}" if e["kind"] else ""
            where = f" → {e['href']}" if e["href"] else ""
            lines.append(f"[{e['i']}]<{e['tag']}{kind}>{e['label']}{where}{'  (下方)' if e['below'] else ''}")
        vh = max(1, data["vh"])
        above = data["scrollY"] / vh
        below = max(0.0, (data["height"] - data["scrollY"] - vh) / vh)
        return {"url": self.page.url, "title": await self.page.title(),
                "scroll": f"上面还有 {above:.1f} 屏，下面还有 {below:.1f} 屏",
                "elements": lines, "text": " ".join(data["text"].split())[:1600]}

    def _indexed(self, index):
        try:
            index = int(index)
        except (TypeError, ValueError):
            raise ValueError("index 要写元素编号，比如 3")
        return self.page.locator(f'[data-twin-idx="{index}"]').first

    async def _settle_after_action(self, action):
        """Run a click/submit; follow a new tab if one opens, then let the page load a bit."""
        context = self.page.context
        try:
            async with context.expect_page(timeout=1500) as opened:
                await action()
            self.page = await opened.value
            self.stack.push_async_callback(self.page.close)
        except BrowserError:
            pass                                  # no new tab (the action itself already ran)
        try:
            await self.page.wait_for_load_state("domcontentloaded", timeout=6000)
        except BrowserError:
            pass
        await self.page.wait_for_timeout(500)
        if not self.permitted(self.page.url):
            raise ValueError(f"页面跳到了不允许的地址：{self.page.url[:120]}")

    async def open_url(self, url: str) -> dict:
        await self.visit(url)
        return await self.state()

    async def click_index(self, index) -> dict:
        target = self._indexed(index)
        if not await target.count():
            raise ValueError(f"现在页面上没有 [{index}]，先看最新的元素列表")
        await self._settle_after_action(lambda: target.click(timeout=5000))
        return await self.state()

    async def type_index(self, index, text: str, submit: bool = False) -> dict:
        target = self._indexed(index)
        if not await target.count():
            raise ValueError(f"现在页面上没有 [{index}]")
        await target.fill(str(text)[:500], timeout=5000)
        if submit:
            await self._settle_after_action(lambda: target.press("Enter"))
        return await self.state()

    async def select_index(self, index, option: str) -> dict:
        target = self._indexed(index)
        await target.select_option(label=str(option), timeout=5000)
        return await self.state()

    async def scroll(self, direction: str = "down") -> dict:
        if self.page is None:
            raise ValueError("还没打开网页：先 open")
        sign = -1 if str(direction).startswith("up") else 1
        await self.page.evaluate("(d) => window.scrollBy(0, d * window.innerHeight * 0.85)", sign)
        await self.page.wait_for_timeout(500)       # lazy-loaded content
        return await self.state()

    async def back(self) -> dict:
        if self.page is None:
            raise ValueError("还没打开网页")
        await self.page.go_back(wait_until="domcontentloaded", timeout=10000)
        return await self.state()

    async def full_text(self) -> dict:
        """The page's whole text (main region when it holds most of it), for the model to read."""
        if self.page is None:
            raise ValueError("还没打开网页")
        text = await self.page.evaluate("""() => {
            const region = [...document.querySelectorAll('main, article, [role=main]')]
                .map(node => node.innerText.trim()).sort((a, b) => b.length - a.length)[0];
            const body = document.body.innerText.trim();
            return region?.length >= body.length * 0.6 ? region : body;
        }""")
        return {"url": self.page.url, "title": await self.page.title(), "text": text}
