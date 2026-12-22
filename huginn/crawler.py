"""
Huginn Crawler — Recursive site crawling with BFS.

The /v1/crawl endpoint engine. Manages concurrent page scraping,
URL deduplication, depth limits, and path filtering.
"""

import asyncio
import hashlib
import heapq
import inspect
import itertools
import logging
import re
import signal
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Optional, Set
from urllib.parse import urlparse

from .browser import BrowserManager
from .documents import fetch_file
from .errors import is_own_fault
from .models import OutputFormat, ScrapeData
from .scraper import Scraper
from .utils import scrape_failure
from .web_address import own_words, shown

logger = logging.getLogger(__name__)


def content_hash(text: str) -> str:
    """Hash cleaned text for duplicate detection.

    Normalizes whitespace before hashing so superficially different
    content (extra spaces, newlines) hashes the same.
    """
    cleaned = re.sub(r'\s+', ' ', text).strip().lower()
    return hashlib.sha256(cleaned.encode('utf-8')).hexdigest()[:16]


MAX_ROBOTS_BYTES = 2 * 1024 * 1024


def _same_site(host: str, other: str) -> bool:
    """Whether two hosts are one site: a leading "www." makes no difference."""
    return host.lower().removeprefix("www.") == other.lower().removeprefix("www.")


def _robots_match(pattern: str, path: str) -> bool:
    """Whether a robots.txt rule covers a path. "*" is any text, and "$" at the end is the end of the path.

    Not a regular expression: a site could write one that takes for ever.
    """
    at_the_end = pattern.endswith("$")
    first, *others = pattern.removesuffix("$").split("*")
    if not path.startswith(first):
        return False
    position = len(first)
    if not others:
        return not at_the_end or position == len(path)
    last = others.pop() if at_the_end else ""
    for part in others:
        found = path.find(part, position)
        if found < 0:
            return False
        position = found + len(part)
    return path.endswith(last) and len(path) - len(last) >= position


class RobotsChecker:
    """The robots.txt rules of one site for every crawler ("User-agent: *").

    The longest rule that covers a path decides, and Allow wins a tie.
    """

    def __init__(self, base_url: str, allow_private: bool = False):
        self.base_url = base_url.rstrip("/")
        self.allow_private = allow_private
        parsed = urlparse(self.base_url)
        self.robots_url = f"{parsed.scheme}://{parsed.netloc}/robots.txt"
        self.rules: Optional[Dict[str, List[str]]] = None  # None = not fetched yet

    async def fetch_rules(self) -> None:
        """Fetch and parse robots.txt. A site without a readable one allows everything."""
        self.rules = {"disallow": [], "allow": []}
        try:
            robots = await fetch_file(
                self.robots_url, timeout=10, allow_private=self.allow_private, max_bytes=MAX_ROBOTS_BYTES
            )
        except Exception as e:
            logger.info("No robots.txt from %s: %s", shown(self.robots_url), own_words(e), exc_info=is_own_fault(e))
            return
        self.rules = self._parse(robots.body.decode("utf-8", "replace"))

    def is_allowed(self, path: str) -> bool:
        """Whether the rules allow a path, with its query. True when they were not fetched yet."""
        if self.rules is None:
            return True

        def longest(rules: List[str]) -> int:
            return max((len(rule) for rule in rules if _robots_match(rule, path)), default=0)

        return longest(self.rules["allow"]) >= longest(self.rules["disallow"])

    def _parse(self, robots_text: str) -> Dict[str, List[str]]:
        """The rules of each group that names "*". Agents named one after another share one group.

        Only Allow and Disallow end the list of agents. Any other line, such as
        Crawl-delay, does not: RFC 9309 and Google's parser read it the same way.
        """
        rules: Dict[str, List[str]] = {"disallow": [], "allow": []}
        for_everyone = False
        naming_agents = False
        for line in robots_text.lstrip("\ufeff").splitlines():
            key, _, value = line.partition("#")[0].partition(":")
            key, value = key.strip().lower(), value.strip()
            if key == "user-agent":
                for_everyone = value == "*" or (naming_agents and for_everyone)
                naming_agents = True
            elif key in rules:
                naming_agents = False
                if for_everyone and value:
                    rules[key].append(value)
        return rules


class CrawlResult:
    """Container for crawl results and progress."""

    def __init__(self, job_id: str):
        self.job_id = job_id
        self.pages: List[ScrapeData] = []
        self.visited: Set[str] = set()
        self.queued: Set[str] = set()
        self.errors: List[str] = []
        self.completed = 0
        self.total_discovered = 0
        self.start_time = time.time()

    @property
    def elapsed(self) -> float:
        return time.time() - self.start_time


@dataclass
class _Run:
    """What the visits of one crawl share."""

    host: str
    path_prefix: str
    page_options: Dict[str, Any]
    on_page: Optional[Callable]
    on_progress: Optional[Callable]
    result: CrawlResult = field(default_factory=lambda: CrawlResult(job_id=""))
    # A heap of (priority, order of discovery, address, depth).
    waiting: List[tuple] = field(default_factory=list)
    order: Iterator[int] = field(default_factory=itertools.count)

    def add(self, url: str, depth: int) -> None:
        """Queue an address. The own site goes first, then the shallow pages, then the short addresses."""
        priority = (not _same_site(urlparse(url).netloc, self.host), depth, len(url))
        heapq.heappush(self.waiting, (priority, next(self.order), url, depth))


# The crawls that Ctrl-C ends, each with its event loop. Only the main thread touches this.
_ends_on_ctrl_c: Dict["Crawler", asyncio.AbstractEventLoop] = {}
_former_ctrl_c_handler: Any = None


def _cancel_crawls(signum, frame) -> None:
    for crawler, loop in list(_ends_on_ctrl_c.items()):
        loop.call_soon_threadsafe(crawler.cancel)


@contextmanager
def _ended_by_ctrl_c(crawler: "Crawler"):
    """Let Ctrl-C end this crawl, which then returns the pages it has.

    Crawls overlap, so they share one handler. The first one sets it, and the
    last one to end puts the former handler back.
    """
    global _former_ctrl_c_handler
    if threading.current_thread() is not threading.main_thread():
        yield  # Python sets signal handlers only in the main thread.
        return
    if not _ends_on_ctrl_c:
        _former_ctrl_c_handler = signal.signal(signal.SIGINT, _cancel_crawls)
    _ends_on_ctrl_c[crawler] = asyncio.get_running_loop()
    try:
        yield
    finally:
        del _ends_on_ctrl_c[crawler]
        if not _ends_on_ctrl_c:
            # None stands for a handler that was not set from Python.
            signal.signal(signal.SIGINT, _former_ctrl_c_handler or signal.SIG_DFL)


class Crawler:
    """Priority web crawler with concurrency, dedup, pagination detection, and SIGINT handling."""

    def __init__(
        self,
        browser: BrowserManager,
        max_depth: int = 3,
        max_pages: int = 100,
        concurrency: int = 5,
        delay: float = 1.0,
        allow_external: bool = False,
        allow_backward: bool = False,
        include_paths: Optional[List[str]] = None,
        exclude_paths: Optional[List[str]] = None,
        skip_duplicates: bool = True,
        ignore_robots: bool = False,
        scrape_kwargs: Optional[Dict[str, Any]] = None,
    ):
        self.browser = browser
        self.scraper = Scraper(browser)
        self.max_depth = max_depth
        self.max_pages = max_pages
        self.concurrency = concurrency
        self.delay = delay
        self.allow_external = allow_external
        self.allow_backward = allow_backward
        self.include_paths = include_paths or []
        self.exclude_paths = exclude_paths or []
        self.skip_duplicates = skip_duplicates
        self.ignore_robots = ignore_robots
        self.scrape_kwargs = scrape_kwargs or {}
        self._robots_checkers: Dict[str, RobotsChecker] = {}
        self._robots_lock = asyncio.Lock()
        self._cancel = False
        self._visits: Set[asyncio.Task] = set()
        self._seen_hashes: Set[str] = set()

    async def close(self) -> None:
        """Close crawler resources (browser, scraper HTTP pool)."""
        await self.scraper.close()
        await self.browser.stop()

    def cancel(self):
        """End the crawl now. crawl() returns the pages it has."""
        self._cancel = True
        for visit in self._visits:
            visit.cancel()

    def is_duplicate(self, text: str, seen_hashes: Set[str]) -> bool:
        """Check if content is a duplicate of a previously seen page."""
        h = content_hash(text)
        if h in seen_hashes:
            return True
        seen_hashes.add(h)
        return False

    async def _robots_allows(self, url: str) -> bool:
        """Fetch and enforce robots.txt once per origin unless explicitly ignored."""
        if self.ignore_robots:
            return True
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        async with self._robots_lock:
            checker = self._robots_checkers.get(origin)
            if checker is None:
                checker = RobotsChecker(
                    origin, allow_private=getattr(self.browser, "allow_private_network", False) is True
                )
                self._robots_checkers[origin] = checker
            if checker.rules is None:
                await checker.fetch_rules()
        query = f"?{parsed.query}" if parsed.query else ""
        return checker.is_allowed((parsed.path or "/") + query)

    # ─── Pagination ──────────────────────────────────────────────────────────
    _PAGINATION_PATTERNS = [
        r"/page/(\d+)",
        r"/p/(\d+)",
        r"/\?(?:.*[&;]|)page=(\d+)",
        r"/\?(?:.*[&;]|)p=(\d+)",
        r"-page-(\d+)",
        r"_(\d+)\.html?",
    ]

    def _detect_pagination(self, links: list[str]) -> Optional[dict]:
        """Detect pagination patterns in discovered links. Returns {base_url, page_numbers}."""
        import re
        seen_bases = {}
        for link in links:
            parsed = urlparse(link)
            for pattern in self._PAGINATION_PATTERNS:
                m = re.search(pattern, parsed.path + "?" + parsed.query)
                if m:
                    page_num = int(m.group(1))
                    base = f"{parsed.scheme}://{parsed.netloc}{parsed.path.rsplit('/', 1)[0]}"
                    if base not in seen_bases:
                        seen_bases[base] = []
                    seen_bases[base].append(page_num)
                    break
        if not seen_bases:
            return None
        best = max(seen_bases.items(), key=lambda x: len(set(x[1])))
        return {"base": best[0], "pages": sorted(set(best[1]))}

    async def crawl(
        self,
        start_url: str,
        scrape_formats: Optional[List[OutputFormat]] = None,
        only_main_content: bool = True,
        timeout: int = 30000,
        on_progress: Optional[Callable] = None,
        on_page: Optional[Callable[[ScrapeData], None]] = None,
    ) -> CrawlResult:
        """
        Priority crawl from start_url, several pages at a time.

        Each page that ends makes room for the next one, so one slow page does
        not hold up the others. No more pages are opened than the limit still
        allows. When this call ends, also by cancellation, no page is being read.

        Args:
            start_url: URL to start crawling from
            scrape_formats: Output formats for each page
            only_main_content: Extract only main content per page
            timeout: Per-page timeout in ms
            on_progress: Optional callback(completed, total) for progress updates
            on_page: Optional callback(page_data) called for *each* page as it
                     completes. Use this for real-time streaming without
                     waiting for the full crawl to finish.
        """
        formats = scrape_formats or [OutputFormat.MARKDOWN]
        start = urlparse(start_url)
        run = _Run(
            host=start.netloc,
            path_prefix="/" if self.allow_backward else start.path.rstrip("/"),
            page_options={
                **self.scrape_kwargs,
                "formats": list(dict.fromkeys([*formats, OutputFormat.LINKS])),
                "only_main_content": only_main_content,
                "timeout": timeout,
            },
            on_page=on_page,
            on_progress=on_progress,
        )
        run.add(start_url, 0)
        run.result.queued.add(self._normalize_url(start_url))

        with _ended_by_ctrl_c(self):
            try:
                while not self._cancel:
                    self._open_pages(run)
                    if not self._visits:
                        break
                    done, _ = await asyncio.wait(self._visits, return_when=asyncio.FIRST_COMPLETED)
                    self._visits -= done
            finally:
                if not self._cancel:  # A second cancel would cut off the closing of a page.
                    for visit in self._visits:
                        visit.cancel()
                await asyncio.gather(*self._visits, return_exceptions=True)
                self._visits.clear()

        run.result.total_discovered = len(run.result.queued)
        return run.result

    def _open_pages(self, run: _Run) -> None:
        """Start as many visits as the concurrency and the page limit leave room for."""
        room = min(self.concurrency, self.max_pages - run.result.completed) - len(self._visits)
        while run.waiting and room > 0:
            _, _, url, depth = heapq.heappop(run.waiting)
            normalized = self._normalize_url(url)
            if normalized in run.result.visited:
                continue
            run.result.visited.add(normalized)
            self._visits.add(asyncio.create_task(self._visit(url, depth, run)))
            room -= 1

    async def _visit(self, url: str, depth: int, run: _Run) -> None:
        """Read one page, keep it and queue its links. A failure is noted in the errors."""
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        try:
            page = await self._read(url, run)
            if page is not None and await self._may_stay_where_it_landed(url, page, depth, run):
                if self.skip_duplicates and page.markdown and self.is_duplicate(page.markdown, self._seen_hashes):
                    logger.info("Skipping duplicate content: %s", shown(url))
                else:
                    await self._keep(page, run)
                self._queue_links(page.links or [], depth + 1, run)
            if run.on_progress:
                run.on_progress(run.result.completed, len(run.result.queued))
        except Exception as e:
            logger.error(f"Crawl error on {shown(url)}: {own_words(e)}", exc_info=is_own_fault(e))
            run.result.errors.append(f"{shown(url)}: {own_words(e)}")

    async def _read(self, url: str, run: _Run) -> Optional[ScrapeData]:
        """The page, or None when it was refused or failed. The errors then say why."""
        if not await self._robots_allows(url):
            logger.info("Skipping robots.txt-disallowed URL: %s", shown(url))
            run.result.errors.append(f"{shown(url)}: blocked by robots.txt")
            return None
        page = await self.scraper.scrape(url=url, **run.page_options)
        failure = scrape_failure(page)
        if failure:
            _, message = failure
            logger.warning("Crawl scrape failed for %s: %s", shown(url), message)
            run.result.errors.append(f"{shown(url)}: {message}")
            return None
        return page

    async def _may_stay_where_it_landed(self, url: str, page: ScrapeData, depth: int, run: _Run) -> bool:
        """Whether the crawl may use a page from the address a redirect led to. The errors say why not.

        A page that another visit has read already is left out without a word.
        The start page names the site to crawl by it. Any other page has to
        land on that site and on a path the request allows.
        """
        metadata = page.metadata or {}
        if not metadata.get("redirected"):
            return True
        landed = metadata["url"]
        normalized = self._normalize_url(landed)
        if normalized != self._normalize_url(url) and normalized in run.result.visited:
            logger.info("Skipping %s, because it leads to a page that was visited", shown(url))
            return False
        run.result.visited.add(normalized)
        if depth == 0:
            self._crawl_the_site_of(landed, run)
        elif not self._in_scope(normalized, run.host, run.path_prefix):
            run.result.errors.append(f"{shown(url)}: redirected out of the crawl, to {shown(landed)}")
            return False
        if not await self._robots_allows(landed):
            run.result.errors.append(f"{shown(url)}: redirected to {shown(landed)}, which robots.txt blocks")
            return False
        return True

    def _crawl_the_site_of(self, landed: str, run: _Run) -> None:
        parts = urlparse(landed)
        run.host = parts.netloc
        if not self.allow_backward and not parts.path.startswith(run.path_prefix):
            run.path_prefix = parts.path.rstrip("/")

    @staticmethod
    async def _keep(page: ScrapeData, run: _Run) -> None:
        run.result.pages.append(page)
        run.result.completed += 1
        if run.on_page:
            answer = run.on_page(page)
            if inspect.isawaitable(answer):
                await answer

    def _queue_links(self, links: List[str], depth: int, run: _Run) -> None:
        for link in links:
            normalized = self._normalize_url(link)
            if normalized in run.result.visited or normalized in run.result.queued:
                continue
            if not self._should_follow(normalized, run.host, depth, base_path_prefix=run.path_prefix):
                continue
            if len(run.result.queued) >= self.max_pages * 2:
                return
            run.result.queued.add(normalized)
            run.add(link, depth)

    def _normalize_url(self, url: str) -> str:
        """Normalize URL for deduplication: strip fragment, trailing slash, query sort."""
        parsed = urlparse(url)
        # Remove fragment
        path = parsed.path.rstrip("/") or "/"
        # Sort query params for consistent hashing
        query_parts = sorted(parsed.query.split("&")) if parsed.query else []
        query = "&".join(query_parts)
        normalized = f"{parsed.scheme}://{parsed.netloc}{path}"
        if query:
            normalized += f"?{query}"
        return normalized

    def _should_follow(self, url: str, base_domain: str, depth: int, base_path_prefix: str = "") -> bool:
        """Determine if a discovered URL should be added to the crawl queue."""
        if depth > self.max_depth:
            return False

        parsed = urlparse(url)

        # Skip non-http(s) URLs
        if parsed.scheme not in ("http", "https"):
            return False

        # Skip common non-content URLs
        skip_extensions = {
            ".pdf", ".zip", ".tar", ".gz", ".png", ".jpg", ".jpeg",
            ".gif", ".svg", ".mp3", ".mp4", ".avi", ".mov", ".woff",
            ".woff2", ".ttf", ".eot", ".ico", ".css", ".js",
        }
        path_lower = parsed.path.lower()
        if any(path_lower.endswith(ext) for ext in skip_extensions):
            return False

        return self._in_scope(url, base_domain, base_path_prefix)

    def _in_scope(self, url: str, base_domain: str, base_path_prefix: str) -> bool:
        """Whether an address is on the site and on a path that this crawl was asked for."""
        parsed = urlparse(url)
        # External link check
        if not self.allow_external and not _same_site(parsed.netloc, base_domain):
            return False

        # Backward crawling check (subpaths only by default)
        if not self.allow_backward and base_path_prefix:
            if not parsed.path.startswith(base_path_prefix):
                return False

        # Include/exclude path filtering
        if self.include_paths:
            if not any(parsed.path.startswith(p) or self._path_match(p, parsed.path) for p in self.include_paths):
                return False

        if self.exclude_paths:
            if any(parsed.path.startswith(p) or self._path_match(p, parsed.path) for p in self.exclude_paths):
                return False

        return True

    @staticmethod
    def _path_match(pattern: str, path: str) -> bool:
        """Simple glob-style path matching."""
        if "*" not in pattern:
            return path.startswith(pattern)
        # Convert simple glob to regex
        regex = pattern.replace(".", r"\.").replace("*", ".*")
        return bool(re.match(f"^{regex}$", path))
