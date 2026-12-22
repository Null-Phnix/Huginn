"""
Huginn Browser Manager

Wraps Playwright (and optionally StarSearch) with stealth patches,
DOM walker integration, and content extraction.
The heart of the system — inherited from Blackreach's battle-tested browser stack.
"""

import asyncio
import base64
import glob
import json
import logging
import re
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple, Union
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from playwright.async_api import Browser, BrowserContext, Page, async_playwright
from playwright.async_api import Error as PlaywrightError
from pydantic import BaseModel, Field

from .config import BrowserConfig
from .errors import HuginnRuntimeError, StarSearchError, text_of
from .guarded_proxy import GuardedProxy
from .web_address import origin

logger = logging.getLogger(__name__)

# Named constants (from Blackreach hardening)
DEFAULT_NAVIGATION_TIMEOUT = 30000
DEFAULT_RENDER_WAIT = 2000
CHALLENGE_WAIT_SECONDS = 8
MAX_CHALLENGE_RETRIES = 3
STEALTH_INIT_JS = """
// Patch navigator.webdriver
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });

// Patch chrome runtime
window.chrome = { runtime: {} };

// Patch permissions
const originalQuery = window.navigator.permissions.query;
window.navigator.permissions.query = (parameters) => (
    parameters.name === 'notifications' ?
        Promise.resolve({ state: Notification.permission }) :
        originalQuery(parameters)
);

// Patch plugins (add common plugins)
Object.defineProperty(navigator, 'plugins', {
    get: () => [1, 2, 3, 4, 5]
});

// Patch languages
Object.defineProperty(navigator, 'languages', {
    get: () => ['en-US', 'en']
});
"""


class WaitStrategy(str, Enum):
    """Smart wait strategies for page navigation.

    Instead of a dumb asyncio.sleep, we can:
    - TIMEOUT: sleep for N ms (backward compatible)
    - SELECTOR: wait for a CSS selector to appear
    - NETWORK_IDLE: wait for network activity to settle
    - DOM_CONTENT_LOADED: wait for DOM ready (fastest)
    """
    TIMEOUT = "timeout"
    SELECTOR = "selector"
    NETWORK_IDLE = "networkidle"
    DOM_CONTENT_LOADED = "domcontentloaded"
    LOAD = "load"


def parse_wait_for(wait_for: Optional[Union[int, float, str]]) -> Tuple[WaitStrategy, Union[int, str]]:
    """Parse the wait_for parameter into a (WaitStrategy, value) tuple.

    Accepts:
        int/float — timeout in ms: (TIMEOUT, int_ms)
        "css.selector" — wait for element: (SELECTOR, "css.selector")
        "networkidle" / "network-idle" / "network_idle" — wait for network idle: (NETWORK_IDLE, 5000)
        "domcontentloaded" — wait for DOM ready: (DOM_CONTENT_LOADED, 0)
        "load" — wait until the page and what it shows are loaded: (LOAD, 0)
        None — default timeout: (TIMEOUT, 3000)
    """
    if wait_for is None:
        return (WaitStrategy.TIMEOUT, 3000)
    if isinstance(wait_for, (int, float)):
        return (WaitStrategy.TIMEOUT, int(wait_for))
    if isinstance(wait_for, str):
        if wait_for in ("networkidle", "network_idle", "network-idle"):
            return (WaitStrategy.NETWORK_IDLE, 5000)
        if wait_for == "domcontentloaded":
            return (WaitStrategy.DOM_CONTENT_LOADED, 0)
        if wait_for == "load":
            return (WaitStrategy.LOAD, 0)
        # Otherwise treat as CSS selector
        return (WaitStrategy.SELECTOR, wait_for)
    return (WaitStrategy.TIMEOUT, 3000)


class ScrollConfig(BaseModel):
    """Configuration for infinite scroll handling.

    Controls how auto_scroll iterates through dynamically-loaded content
    (infinite scroll pages, lazy-loaded images, load-more buttons).
    """
    max_scrolls: int = Field(default=10, ge=1, description="Maximum number of scroll iterations")
    delay_ms: int = Field(default=500, ge=0, description="Delay in ms between scrolls for content to load")
    scroll_to_bottom: bool = Field(default=True, description="Scroll back to top after finishing")


class StarSearchBackend:
    """Communicates with the StarSearch daemon via Unix socket.

    The StarSearch daemon provides stealth-first browsing powered by
    Rust and 80+ browser fingerprints.  It speaks a simple JSON-over-
    Unix-socket protocol: each command is a JSON object terminated by
    a newline, and each response is likewise.

    This adapter is retained for direct library users. API scraping uses the
    request-scoped TCP bridge in ``starsearch_scrape.py`` so containers can
    reach the host daemon.
    """

    def __init__(self, socket_path: Optional[str] = None):
        self.socket_path = socket_path
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._connected = False
        self._sid: Optional[str] = None

    # ── socket discovery ─────────────────────────────────────────────────

    @staticmethod
    def _discover_socket() -> Optional[str]:
        """Find the StarSearch daemon socket under /tmp/starsearch-*/daemon.sock."""
        pattern = "/tmp/starsearch-*/daemon.sock"
        matches = sorted(glob.glob(pattern))
        if matches:
            logger.info(f"StarSearch daemon socket found: {matches[0]}")
            return matches[0]
        logger.warning("No StarSearch daemon socket found")
        return None

    # ── lifecycle ───────────────────────────────────────────────────────

    async def start(self) -> bool:
        """Connect to the StarSearch daemon.  Returns True on success."""
        path = self.socket_path or self._discover_socket()
        if path:
            self.socket_path = path
        else:
            logger.warning("StarSearch: no socket path available, cannot start")
            return False

        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_unix_connection(self.socket_path),
                timeout=5.0,
            )
            handshake = await self._exchange(
                {"starsearch": "1.0", "client_version": "huginn"}
            )
            if not handshake.get("compatible"):
                raise StarSearchError("handshake", handshake.get("error") or "IncompatibleProtocol")
            created = await self._exchange({
                "v": 1,
                "cmd": "new_session",
                "sid": None,
                "opts": {"human_level": 1},
            })
            if not created.get("ok") or not created.get("sid"):
                raise StarSearchError("new_session", created.get("error"))
            self._sid = created["sid"]
            self._connected = True
            logger.info(f"StarSearch backend connected to {self.socket_path}")
            return True
        except Exception as exc:
            logger.warning(f"StarSearch: failed to connect to {self.socket_path}: {text_of(exc)}")
            self._connected = False
            return False

    async def stop(self):
        """Close this session without shutting down the shared daemon."""
        if self._connected:
            try:
                await self._send_command({"cmd": "close_session"})
            except Exception:
                pass
        if self._writer:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except Exception:
                pass
        self._reader = None
        self._writer = None
        self._connected = False
        self._sid = None

    # ── low-level protocol ──────────────────────────────────────────────

    async def _exchange(self, command: Dict[str, Any]) -> Dict[str, Any]:
        """Send one raw JSON-lines message and receive one response."""
        if self._writer is None or self._reader is None:
            raise HuginnRuntimeError("StarSearch transport is not connected")
        payload = json.dumps(command) + "\n"
        self._writer.write(payload.encode("utf-8"))
        await self._writer.drain()

        # Read response line
        data = await asyncio.wait_for(self._reader.readline(), timeout=60.0)
        if not data:
            raise HuginnRuntimeError("StarSearch daemon closed the connection")
        return json.loads(data.decode("utf-8").strip())

    async def _send_command(self, command: Dict[str, Any]) -> Dict[str, Any]:
        """Send a versioned command scoped to this adapter's session."""
        if not self._connected or not self._sid:
            raise HuginnRuntimeError("StarSearch backend is not connected")
        payload = {"v": 1, "sid": self._sid, **command}
        response = await self._exchange(payload)
        if not response.get("ok"):
            raise StarSearchError(str(command.get("cmd")), response.get("error"))
        return response

    # ── high-level API ───────────────────────────────────────────────────

    async def navigate(self, url: str) -> bool:
        """Navigate the daemon to *url*.  Returns True on success."""
        await self._send_command({"cmd": "navigate", "url": url})
        return True

    async def extract_content(self) -> Dict[str, Any]:
        """Return the structured page content from the daemon."""
        resp = await self._send_command({"cmd": "get_content"})
        result = resp.get("result") or {}
        html = result.get("html", "")
        soup = BeautifulSoup(html, "html.parser")
        title = soup.title.get_text(strip=True) if soup.title else ""
        description_tag = soup.find("meta", attrs={"name": "description"})
        html_tag = soup.find("html")
        return {
            "html": html,
            "text": result.get("text", ""),
            "title": title,
            "description": description_tag.get("content", "") if description_tag else "",
            "language": html_tag.get("lang", "en") if html_tag else "en",
            "url": "",
        }

    async def get_links(self, base_url: Optional[str] = None) -> List[str]:
        """Return discovered links, optionally filtered to *base_url*'s domain."""
        resp = await self._send_command({
            "cmd": "evaluate",
            "script": "Array.from(document.querySelectorAll('a[href]'), a => a.href)",
        })
        links: List[str] = (resp.get("result") or {}).get("value") or []
        if base_url:
            domain = urlparse(base_url).netloc
            links = [link for link in links if urlparse(link).netloc == domain]
        return links

    async def take_screenshot(self, full_page: bool = True) -> str:
        """Return a base64-encoded screenshot."""
        resp = await self._send_command({"cmd": "screenshot"})
        return (resp.get("result") or {}).get("data", "")


class BrowserManager:
    """Manages Playwright browser instances with stealth and content extraction.

    When *config* is supplied and ``config.backend == 'starsearch'``, the
    manager delegates to a :class:`StarSearchBackend` instead of Playwright.
    Playwright fallback is an explicit compatibility option. Production
    StarSearch mode fails closed by default.

    When *config* is ``None`` (the default) the manager behaves exactly as
    before — pure Playwright — preserving full backward compatibility.
    """

    def __init__(self, headless: bool = True, stealth: bool = True,
                 navigation_timeout: int = DEFAULT_NAVIGATION_TIMEOUT,
                 viewport: Tuple[int, int] = (1920, 1080),
                 user_agent: Optional[str] = None,
                 config: Optional[BrowserConfig] = None):
        self.headless = headless
        self.stealth = stealth
        self.navigation_timeout = navigation_timeout
        self.viewport = viewport
        self.user_agent = user_agent
        self.allow_private_network = False
        self.allow_playwright_fallback = True

        # Decide backend
        self._backend_name: str = "playwright"
        self._starsearch: Optional[StarSearchBackend] = None

        if config is not None:
            self._backend_name = config.backend
            # Override scalar settings from config when they differ from defaults
            if config.headless != headless:
                self.headless = config.headless
            if config.stealth_mode != stealth:
                self.stealth = config.stealth_mode
            if config.navigation_timeout != navigation_timeout:
                self.navigation_timeout = config.navigation_timeout
            if config.viewport_width and config.viewport_height:
                self.viewport = (config.viewport_width, config.viewport_height)
            if config.user_agent is not None:
                self.user_agent = config.user_agent
            self.allow_private_network = config.allow_private_network
            self.allow_playwright_fallback = config.allow_playwright_fallback

        self._playwright = None
        self._browser: Optional[Browser] = None
        self._contexts: List[BrowserContext] = []
        self._guards: Dict[tuple, Tuple[GuardedProxy, Dict[str, str]]] = {}  # One for each proxy in use.
        self._guards_lock = asyncio.Lock()
        self.last_status_code: int = 0
        self.last_url: str = ""
        # Firecrawl parity: per-request TLS verification toggle.
        # Set this before calling scrape() to override the default.
        # The scraper reads it via getattr() so a bare mock (no attr)
        # falls back to True — preserving existing test behaviour.
        self.ignore_https_errors: bool = True

    # ── lifecycle ─────────────────────────────────────────────────────────

    async def start(self):
        """Launch browser with stealth configuration."""
        # StarSearch sessions are request-scoped and handled by
        # starsearch_scrape.py.  Keep Playwright warm as an explicit fallback
        # for options the daemon cannot yet enforce (custom headers, mobile
        # emulation, ad interception, strict TLS).  The old code instantiated
        # StarSearchBackend here and returned before creating Playwright, after
        # which new_context() dereferenced a missing browser.
        if self._backend_name == "starsearch":
            from .starsearch_scrape import tcp_addr
            if tcp_addr():
                logger.info(
                    "BrowserManager: StarSearch primary (Playwright fallback=%s)",
                    self.allow_playwright_fallback,
                )
                if not self.allow_playwright_fallback:
                    return
            else:
                message = "browser.backend=starsearch but HUGINN_STARSEARCH_TCP is unset"
                if not self.allow_playwright_fallback:
                    raise HuginnRuntimeError(message)
                logger.warning("%s; explicit Playwright compatibility fallback enabled", message)

        # Playwright path (default or fallback)
        if self._browser:
            return

        self._playwright = await async_playwright().start()
        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
        ]
        if not self.allow_private_network:
            # WebRTC sends UDP past every proxy, so past GuardedProxy too.
            launch_args.append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")

        try:
            self._browser = await self._playwright.chromium.launch(
                headless=self.headless,
                args=launch_args,
            )
        except Exception as e:
            logger.error(f"Failed to launch browser: {text_of(e)}")
            if self._playwright:
                await self._playwright.stop()
                self._playwright = None
            raise
        logger.info(f"Browser launched (headless={self.headless}, stealth={self.stealth})")

    async def stop(self):
        """Shut down browser and clean up."""
        if self._starsearch:
            await self._starsearch.stop()
            self._starsearch = None
            return

        for ctx in self._contexts:
            try:
                await ctx.close()
            except Exception:
                pass
        self._contexts.clear()
        if self._browser:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        for guard, _ in self._guards.values():
            await guard.close()
        self._guards.clear()
        if self._playwright:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None

    # ── context / page creation ───────────────────────────────────────────

    async def _guard(self, proxy: Optional[Dict[str, str]]) -> Dict[str, str]:
        """The setting of the proxy that keeps the browser off private addresses, on the way to *proxy*."""
        key = tuple(sorted((proxy or {}).items()))
        async with self._guards_lock:
            if key not in self._guards:
                guard = GuardedProxy(proxy)
                self._guards[key] = guard, await guard.start()
            return self._guards[key][1]

    async def new_context(
        self,
        proxy: Optional[Dict[str, str]] = None,
        ignore_https_errors: Optional[bool] = None,
        device: Optional[Dict[str, Any]] = None,
        locale: Optional[str] = None,
    ) -> BrowserContext:
        """Create a new browser context with stealth config.

        ``ignore_https_errors`` defaults to the ``BrowserManager.ignore_https_errors``
        instance attribute (itself defaulting to True for backward-compat with
        Huginn's historical hardcoded behaviour). The instance attribute can be
        set before calling ``scrape()`` to change the behaviour per-request
        (Firecrawl parity: ``skipTlsVerification`` field on ``ScrapeRequest``).
        Explicitly passing ``ignore_https_errors`` to this method overrides the
        instance attribute for this call only.
        """
        # Resolve: explicit arg > instance attr > default True
        if ignore_https_errors is None:
            ignore_https_errors = getattr(self, "ignore_https_errors", True)
        if self._backend_name == "starsearch" and not self.allow_playwright_fallback:
            raise HuginnRuntimeError(
                "Playwright context requested while StarSearch-only production mode is active"
            )
        if not self._browser:
            await self.start()

        context_kwargs = {
            "viewport": {"width": self.viewport[0], "height": self.viewport[1]},
            "user_agent": self.user_agent,
            "java_script_enabled": True,
            "ignore_https_errors": ignore_https_errors,
        }
        if not self.allow_private_network:
            # Chromium goes around a proxy for this machine's own addresses, unless told not to.
            context_kwargs["proxy"] = {**await self._guard(proxy), "bypass": "<-loopback>"}
        elif proxy:
            context_kwargs["proxy"] = proxy
        if locale:
            context_kwargs["locale"] = locale

        # Firecrawl parity: when a device descriptor is provided (mobile emulation),
        # its fields override the default viewport / user_agent / etc. The device
        # dict comes from playwright.devices[...] (e.g. "iPhone 13") and includes
        # viewport, user_agent, is_mobile, has_touch, device_scale_factor.
        if device:
            context_kwargs.update(device)

        context = await self._browser.new_context(**context_kwargs)
        context.set_default_navigation_timeout(self.navigation_timeout)
        context.set_default_timeout(self.navigation_timeout)

        if self.stealth:
            await context.add_init_script(STEALTH_INIT_JS)

        self._contexts.append(context)
        return context

    async def new_page(self, context: Optional[BrowserContext] = None) -> Page:
        """Create a new page with stealth patches applied."""
        if context is None:
            context = await self.new_context()
        page = await context.new_page()

        # Additional stealth patches on page level
        if self.stealth:
            await page.add_init_script(STEALTH_INIT_JS)

        return page

    async def send_headers_to_one_site(
        self, page: Page, url: str, headers: Dict[str, str], proxy: Optional[Dict[str, str]] = None
    ) -> None:
        """Add *headers* to what the page asks of the site of *url*, and to nothing else.

        They can hold a secret. Playwright's own ways would also give them to every
        other site the page loads from, or that a redirect leads to. A frame of
        another site and a worker ask without them. *proxy* is that of the context.
        """
        site = origin(url)
        names = {name.lower() for name in headers}
        login = (proxy or {}) if self.allow_private_network else await self._guard(proxy)
        session = await page.context.new_cdp_session(page)
        answering: set[asyncio.Task] = set()
        logged_in: set[str] = set()

        async def answer(command: str, reply: Dict[str, Any]) -> None:
            try:
                await session.send(command, reply)
            except PlaywrightError:
                pass  # The page was closed, or it no longer wants this request.

        def reply_with(command: str, **reply: Any) -> None:
            task = asyncio.ensure_future(answer(command, reply))
            answering.add(task)
            task.add_done_callback(answering.discard)

        def pass_on(paused: Dict[str, Any]) -> None:
            request = paused["request"]
            changed = {}
            if origin(request["url"]) == site:
                kept = {name: value for name, value in request["headers"].items() if name.lower() not in names}
                changed["headers"] = [{"name": name, "value": value} for name, value in {**kept, **headers}.items()]
            reply_with("Fetch.continueRequest", requestId=paused["requestId"], **changed)

        def log_in(asked: Dict[str, Any]) -> None:
            """Playwright is not asked for the login of the proxy once somebody else looks at the requests."""
            request_id, response = asked["requestId"], {"response": "Default"}
            by_proxy = asked["authChallenge"].get("source") == "Proxy"
            if by_proxy and login.get("username") and request_id not in logged_in:
                logged_in.add(request_id)  # A login that is refused is not tried again.
                response = {
                    "response": "ProvideCredentials",
                    "username": login["username"],
                    "password": login.get("password") or "",
                }
            reply_with("Fetch.continueWithAuth", requestId=request_id, authChallengeResponse=response)

        session.on("Fetch.requestPaused", pass_on)
        session.on("Fetch.authRequired", log_in)
        await session.send("Fetch.enable", {"handleAuthRequests": True})

    # ── navigation ────────────────────────────────────────────────────────

    async def navigate(self, page: Page, url: str, wait_until: str = "domcontentloaded") -> bool:
        """Navigate to URL with challenge detection and handling."""
        # StarSearch path — uses its own browsing engine
        if self._starsearch:
            return await self._starsearch.navigate(url)

        # Playwright path
        self.last_status_code = 0
        self.last_url = url
        visited = [url]

        def note(request) -> None:
            if request.is_navigation_request() and request.frame == page.main_frame:
                visited.append(request.url)

        page.on("request", note)
        try:
            response = await page.goto(url, wait_until=wait_until)
            if not response:
                logger.warning(f"No response for {url}")
                self.last_status_code, self.last_url = 0, url  # Another navigation may have set them.
                return False

            # Handle challenge pages (Cloudflare, etc.)
            if await self._is_challenge_page(page):
                await self._handle_challenge(page)

            # Set last, with no wait before the return, so another navigation
            # cannot put its own in between.
            self.last_status_code = response.status
            self.last_url = response.url  # Where redirects ended.
            return response.ok
        except Exception as e:
            logger.error(f"Navigation failed for {url}: {text_of(e)}")
            self.last_status_code, self.last_url = 0, visited[-1]
            return False
        finally:
            page.remove_listener("request", note)

    async def smart_wait(self, page: Page, strategy: WaitStrategy, value, timeout_ms: int = 10000):
        """Apply intelligent wait strategy to the page.

        Args:
            page: Playwright page object
            strategy: WaitStrategy enum value
            value: Timeout in ms (TIMEOUT), selector string (SELECTOR), or unused
            timeout_ms: Max time to wait for selector/networkidle
        """
        if strategy == WaitStrategy.TIMEOUT:
            await asyncio.sleep(value / 1000)
        elif strategy == WaitStrategy.SELECTOR:
            try:
                await page.wait_for_selector(value, timeout=timeout_ms)
            except Exception as e:
                logger.warning(f"Selector wait failed for '{value}': {text_of(e)}")
        elif strategy in (WaitStrategy.NETWORK_IDLE, WaitStrategy.LOAD):
            try:
                await page.wait_for_load_state(strategy.value, timeout=timeout_ms)
            except Exception:
                pass  # A complex page may never get there, and it can be read all the same.
        elif strategy == WaitStrategy.DOM_CONTENT_LOADED:
            try:
                await page.wait_for_load_state("domcontentloaded")
            except Exception:
                pass  # already loaded

    # ── infinite scroll ──────────────────────────────────────────────────────

    async def auto_scroll(self, page: Page, config: Optional[ScrollConfig] = None) -> int:
        """Auto-scroll a page to load lazy/dynamic content.

        Scrolls down repeatedly, waiting for new content to load between
        each scroll. Stops when the page height stops changing or max_scrolls
        is reached. Optionally scrolls back to the top when done.

        Args:
            page: Playwright page object
            config: ScrollConfig controlling behavior (uses defaults if None)

        Returns:
            Number of scrolls performed.
        """
        if config is None:
            config = ScrollConfig()

        scroll_count = 0
        last_height = 0

        for _ in range(config.max_scrolls):
            current_height = await page.evaluate("document.body.scrollHeight")
            if current_height == last_height and scroll_count > 0:
                break  # No more content loading

            last_height = current_height

            # Scroll to bottom
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            scroll_count += 1

            # Wait for new content to load
            await asyncio.sleep(config.delay_ms / 1000)

        # Scroll back to top if requested
        if config.scroll_to_bottom:
            await page.evaluate("window.scrollTo(0, 0)")

        return scroll_count

    # ── content extraction ─────────────────────────────────────────────────

    async def extract_content(self, page: Page) -> Dict[str, Any]:
        """
        Extract page content using the DOM walker approach.
        Returns structured data: text, links, interactive elements, metadata.
        """
        # StarSearch path
        if self._starsearch:
            return await self._starsearch.extract_content()

        # Playwright path
        # Wait for content to render
        try:
            await page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:
            pass  # networkidle can timeout on complex pages, that's ok

        # Run DOM walker extraction
        result = await page.evaluate("""() => {
            const output = {
                title: document.title,
                url: window.location.href,
                description: '',
                language: document.documentElement.lang || 'en',
                links: [],
                interactive: [],
                text: '',
                headings: [],
                meta: {}
            };

            // Meta description
            const metaDesc = document.querySelector('meta[name="description"]');
            if (metaDesc) output.description = metaDesc.content || '';

            // Meta tags
            document.querySelectorAll('meta').forEach(m => {
                const name = m.getAttribute('name') || m.getAttribute('property') || m.getAttribute('http-equiv');
                const content = m.getAttribute('content');
                if (name && content) output.meta[name] = content;
            });

            // Extract links
            document.querySelectorAll('a[href]').forEach(a => {
                const href = a.href;
                if (href && !href.startsWith('javascript:')) {
                    output.links.push({
                        href: href,
                        text: (a.textContent || '').trim().substring(0, 200),
                        rel: a.getAttribute('rel') || '',
                    });
                }
            });

            // Extract headings for structure
            document.querySelectorAll('h1, h2, h3, h4, h5, h6').forEach(h => {
                output.headings.push({
                    level: parseInt(h.tagName[1]),
                    text: (h.textContent || '').trim().substring(0, 500),
                    id: h.id || ''
                });
            });

            // Extract main content
            // Try <main>, <article>, then fall back to body
            let mainEl = document.querySelector('main') ||
                         document.querySelector('article') ||
                         document.querySelector('[role="main"]');

            // arxiv: abstract is in <blockquote> or .abstract div
            if (!mainEl && window.location.hostname.includes('arxiv.org')) {
                mainEl = document.querySelector('.abstract') ||
                         document.querySelector('blockquote') ||
                         document.querySelector('.full-text');
            }

            if (!mainEl) {
                // Try largest content block heuristic
                const candidates = document.querySelectorAll('div, section');
                let maxSize = 0;
                candidates.forEach(el => {
                    const textLen = (el.textContent || '').length;
                    if (textLen > maxSize && textLen < document.body.textContent.length * 0.95) {
                        maxSize = textLen;
                        mainEl = el;
                    }
                });
            }

            const contentEl = mainEl || document.body;

            // Clean content: remove scripts, styles, nav, footer, ads
            const clone = contentEl.cloneNode(true);
            const removeSelectors = [
                'script', 'style', 'noscript', 'nav', 'header', 'footer',
                '.nav', '.header', '.footer', '.sidebar', '.ad', '.ads',
                '.cookie', '.popup', '.modal', '.overlay', '.banner',
                '[role="navigation"]', '[role="banner"]', '[role="contentinfo"]',
                '.social-share', '.related-posts', '.comments'
            ];
            removeSelectors.forEach(sel => {
                try {
                    clone.querySelectorAll(sel).forEach(el => el.remove());
                } catch(e) {}
            });

            // Get cleaned text
            output.text = (clone.textContent || '').replace(/\\s+/g, ' ').trim();

            // Remove links that are inside removed elements
            output.links = output.links.filter(l => {
                try {
                    return document.body.contains(document.querySelector(`a[href="${l.href}"]`));
                } catch { return true; }
            });

            return output;
        }""")

        return result

    async def to_markdown(self, page: Page, content: Optional[Dict] = None) -> str:
        """
        Convert page content to clean Markdown.
        Uses a JS-based HTML-to-markdown approach for maximum fidelity.
        """
        # StarSearch doesn't have a separate markdown endpoint —
        # we build it from extract_content().  The Playwright path
        # uses its own JS evaluator, which produces richer output.
        if self._starsearch:
            if content is None:
                content = await self.extract_content(page)
            # Lightweight markdown from structured content
            md_parts = []
            if content.get("title"):
                md_parts.append(f"# {content['title']}\n")
            if content.get("description"):
                md_parts.append(f"> {content['description']}\n")
            if content.get("text"):
                md_parts.append(content["text"])
            return "\n".join(md_parts)

        if content is None:
            content = await self.extract_content(page)

        md_parts = []

        # Title
        if content.get("title"):
            md_parts.append(f"# {content['title']}\n")

        # Meta description
        if content.get("description"):
            md_parts.append(f"> {content['description']}\n")

        # Headings and content
        md_text = await page.evaluate("""() => {
            const clone = (document.querySelector('main') ||
                          document.querySelector('article') ||
                          document.querySelector('[role="main"]') ||
                          document.body).cloneNode(true);

            // Remove noise
            const removeSelectors = [
                'script', 'style', 'noscript', 'nav', 'footer',
                '.nav', '.header', '.footer', '.sidebar', '.ad',
                '.cookie', '.popup', '.modal', '.overlay',
                '[role="navigation"]', '[role="banner"]', '[role="contentinfo"]',
                '.social-share', '.related-posts', '.comments'
            ];
            removeSelectors.forEach(sel => {
                try { clone.querySelectorAll(sel).forEach(el => el.remove()); } catch(e) {}
            });

            // Convert HTML to simple markdown
            function htmlToMd(el) {
                let result = '';
                for (const node of el.childNodes) {
                    if (node.nodeType === 3) {  // Text
                        result += node.textContent;
                    } else if (node.nodeType === 1) {  // Element
                        const tag = node.tagName.toLowerCase();
                        const inner = htmlToMd(node);

                        switch(tag) {
                            case 'h1': result += `# ${inner.trim()}\\n\\n`; break;
                            case 'h2': result += `## ${inner.trim()}\\n\\n`; break;
                            case 'h3': result += `### ${inner.trim()}\\n\\n`; break;
                            case 'h4': result += `#### ${inner.trim()}\\n\\n`; break;
                            case 'h5': result += `##### ${inner.trim()}\\n\\n`; break;
                            case 'h6': result += `###### ${inner.trim()}\\n\\n`; break;
                            case 'p': result += `${inner.trim()}\\n\\n`; break;
                            case 'a':
                                const href = node.getAttribute('href') || '';
                                result += href ? `[${inner.trim()}](${href})` : inner;
                                break;
                            case 'strong': case 'b': result += `**${inner.trim()}**`; break;
                            case 'em': case 'i': result += `*${inner.trim()}*`; break;
                            case 'code': result += `\\`${inner.trim()}\\``; break;
                            case 'pre': result += `\\`\\`\\`\\n${inner.trim()}\\n\\`\\`\\`\\n\\n`; break;
                            case 'blockquote': result += `> ${inner.trim()}\\n\\n`; break;
                            case 'ul': case 'ol': result += `${inner}\\n`; break;
                            case 'li': result += `- ${inner.trim()}\\n`; break;
                            case 'br': result += '\\n'; break;
                            case 'hr': result += '---\\n\\n'; break;
                            case 'img':
                                const src = node.getAttribute('src') || '';
                                const alt = node.getAttribute('alt') || '';
                                result += `![${alt}](${src})`;
                                break;
                            case 'table': result += inner + '\\n'; break;
                            case 'tr':
                                const cells = [...node.querySelectorAll('td, th')].map(c => c.textContent.trim());
                                result += `| ${cells.join(' | ')} |\\n`;
                                if (node.querySelector('th')) {
                                    result += `| ${cells.map(() => '---').join(' | ')} |\\n`;
                                }
                                break;
                            case 'th': case 'td': break;  // handled by tr
                            case 'figure': result += `${inner}\\n`; break;
                            case 'figcaption': result += `*${inner.trim()}*\\n`; break;
                            case 'div': case 'section': case 'article': result += `${inner}\\n`; break;
                            case 'span': result += inner; break;
                            default: result += inner; break;
                        }
                    }
                }
                return result;
            }

            return htmlToMd(clone);
        }""")

        # Clean up excessive whitespace
        md_text = re.sub(r'\n{3,}', '\n\n', md_text)
        md_text = md_text.strip()

        if md_text:
            md_parts.append(md_text)

        return '\n'.join(md_parts)

    async def to_html(self, page: Page, only_main: bool = True) -> str:
        """Extract page HTML, optionally just main content."""
        # StarSearch path: use content from extract_content
        if self._starsearch:
            content = await self._starsearch.extract_content()
            # The daemon returns structured data, not raw HTML.
            # When using StarSearch we can only return the text content.
            # For real HTML, the caller should use Playwright.
            return content.get("html", content.get("text", ""))

        if only_main:
            html = await page.evaluate("""() => {
                const main = document.querySelector('main') ||
                             document.querySelector('article') ||
                             document.querySelector('[role="main"]') ||
                             document.body;
                return main ? main.innerHTML : '';
            }""")
        else:
            html = await page.content()
        return html

    async def get_links(self, page: Page, base_url: Optional[str] = None) -> List[str]:
        """Extract all links from page, resolving relative URLs."""
        # StarSearch path
        if self._starsearch:
            return await self._starsearch.get_links(base_url)

        # Playwright path
        raw_links = await page.evaluate("""() => {
            const links = [];
            document.querySelectorAll('a[href]').forEach(a => {
                const href = a.href;
                if (href && !href.startsWith('javascript:') && !href.startsWith('#')) {
                    links.push(href);
                }
            });
            return [...new Set(links)];
        }""")

        if base_url:
            # Filter to same domain if base_url provided
            parsed = urlparse(base_url)
            domain = parsed.netloc
            raw_links = [link for link in raw_links if urlparse(link).netloc == domain]

        return raw_links

    async def take_screenshot(self, page: Page, full_page: bool = True) -> str:
        """Take screenshot and return as base64 string."""
        # StarSearch path
        if self._starsearch:
            return await self._starsearch.take_screenshot(full_page=full_page)

        # Playwright path
        buf = await page.screenshot(full_page=full_page)
        return base64.b64encode(buf).decode("utf-8")

    async def _is_challenge_page(self, page: Page) -> bool:
        """Detect if page is a challenge/CAPTCHA interstitial."""
        try:
            content = (await page.title() + " " + await page.evaluate(
                "() => (document.body || {}).textContent || ''"
            )).lower()

            challenge_indicators = [
                "checking your browser",
                "cloudflare",
                "please wait",
                "verify you are human",
                "are you a robot",
                "just a moment",
                "ddos protection",
            ]
            return any(ind in content for ind in challenge_indicators)
        except Exception:
            return False

    async def _handle_challenge(self, page: Page):
        """Wait for challenge page to resolve automatically."""
        logger.info("Challenge page detected, waiting for resolution...")
        for i in range(MAX_CHALLENGE_RETRIES):
            await asyncio.sleep(CHALLENGE_WAIT_SECONDS)
            if not await self._is_challenge_page(page):
                logger.info("Challenge resolved after waiting")
                return
        logger.warning("Challenge not resolved after max retries")

    async def execute_actions(self, page: Page, actions: List[dict]):
        """Execute a sequence of browser actions."""
        # StarSearch doesn't support composite actions yet —
        # fall through to Playwright (actions require a Page object anyway)
        for action in actions:
            action_type = action.get("type", "")
            try:
                if action_type == "click":
                    selector = action.get("selector", "")
                    if selector:
                        await page.click(selector)
                elif action_type == "wait":
                    ms = action.get("amount", 1000)
                    await asyncio.sleep(ms / 1000)
                elif action_type == "scroll":
                    direction = action.get("direction", "down")
                    try:
                        amount = int(action.get("amount", 500))
                    except (ValueError, TypeError):
                        logger.warning(f"Invalid scroll amount: {action.get('amount')}")
                        amount = 500
                    if direction == "down":
                        await page.evaluate(f"window.scrollBy(0, {amount})")
                    else:
                        await page.evaluate(f"window.scrollBy(0, -{amount})")
                elif action_type == "screenshot":
                    pass  # screenshots handled in result collection
                elif action_type == "type":
                    selector = action.get("selector", "")
                    text = action.get("text", "")
                    if selector and text:
                        await page.fill(selector, text)
                elif action_type == "press":
                    key = action.get("key", "Enter")
                    await page.keyboard.press(key)
                elif action_type == "select":
                    selector = action.get("selector", "")
                    values = action.get("values")
                    value = action.get("value")
                    if selector:
                        if values:
                            await page.select_option(selector, values)
                        elif value:
                            await page.select_option(selector, value)
                        else:
                            logger.warning(f"Select action requires values or value: {action}")
                elif action_type == "hover":
                    selector = action.get("selector", "")
                    if selector:
                        await page.hover(selector)
                elif action_type == "wait_for_selector":
                    selector = action.get("selector", "")
                    timeout_ms = action.get("timeout", 10000)
                    if selector:
                        await page.wait_for_selector(selector, timeout=timeout_ms)
                else:
                    logger.warning(f"Unknown action type: {action_type}")
            except Exception as e:
                logger.warning(f"Action failed: {action_type} - {text_of(e)}")

    @property
    def backend(self) -> str:
        """Return the name of the active backend (``'playwright'`` or ``'starsearch'``)."""
        if self._starsearch is not None:
            return "starsearch"
        return self._backend_name
