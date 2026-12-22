"""
Huginn Mapper — Fast URL discovery without full content extraction.

The /v1/map and /v1/graph engine: the links of a page, and the sitemaps of its site.
"""

import asyncio
import logging
import re
import time
import zlib
from dataclasses import dataclass, field
from html import unescape
from typing import Dict, List, Optional, Set, Tuple
from urllib.parse import urljoin

from defusedxml import DefusedXmlException, ElementTree

from .browser import BrowserManager
from .documents import DocumentError, DocumentFetchError, fetch_file
from .models import CrawlGraph, OutputFormat, PageEdge, PageNode
from .scraper import Scraper
from .utils import UnreadablePageError, _map_exception_to_error_code, require_page
from .web_address import has_default_port, joined, own_words, shown, web_parts

logger = logging.getLogger(__name__)

# How far an index of sitemaps is followed. One sitemap holds up to 50,000 addresses.
_MAX_SITEMAPS = 50
_SITEMAPS_AT_ONCE = 5
_SITEMAPS_SECONDS = 30.0
_ONE_SITEMAP_SECONDS = 10.0
_MAX_SITEMAP_BYTES = 10 * 1024 * 1024
_MAX_WARNINGS = 5

_LOC = re.compile(r"<loc>\s*(https?://[^<]+?)\s*</loc>", re.IGNORECASE)


def _site(address: str) -> Optional[Tuple[str, Optional[int]]]:
    """Host and port that name a site. "www." is no site of its own, and a usual port is None."""
    parts = web_parts(address)
    if parts is None:
        return None
    return (parts.hostname or "").removeprefix("www."), None if has_default_port(address) else parts.port


@dataclass(frozen=True)
class _Scope:
    """Which addresses belong to the map."""

    sites: frozenset
    include_subdomains: bool = False

    @classmethod
    def around(cls, *addresses: str, include_subdomains: bool) -> "_Scope":
        return cls(frozenset(site for a in addresses if (site := _site(a))), include_subdomains)

    def holds(self, address: str) -> bool:
        site = _site(address)
        if site is None:
            return False
        host, port = site
        below = (port == p and host.endswith(f".{h}") for h, p in self.sites)
        return site in self.sites or (self.include_subdomains and any(below))


@dataclass(frozen=True)
class _Page:
    links: Set[str]
    title: str
    status: int
    landed: str  # Where the address led to.


@dataclass
class _Sitemap:
    pages: Set[str] = field(default_factory=set)
    sitemaps: Set[str] = field(default_factory=set)


def _parse_sitemap(body: bytes) -> _Sitemap:
    """The pages or the further sitemaps that a sitemap names. Empty for a file that is none."""
    if body.startswith(b"\x1f\x8b"):
        try:
            body = zlib.decompressobj(31).decompress(body, _MAX_SITEMAP_BYTES)
        except zlib.error:
            return _Sitemap()
    try:
        root = ElementTree.fromstring(body)
    except (ElementTree.ParseError, DefusedXmlException, ValueError, LookupError):  # The last one for an unknown encoding.
        # Broken XML, or a file that was cut off, can still hold whole addresses.
        text = body.decode("utf-8", "replace")
        found = {unescape(address) for address in _LOC.findall(text)}
        return _Sitemap(sitemaps=found) if "<sitemapindex" in text.lower() else _Sitemap(pages=found)
    found = {"url": set(), "sitemap": set()}
    for entry in root:
        kind = str(entry.tag).rpartition("}")[2]
        for child in entry if kind in found else ():
            # An image or a video of the page has a loc too, in a namespace of its own.
            if child.text and child.tag == entry.tag.removesuffix(kind) + "loc":
                found[kind].add(child.text.strip())
    return _Sitemap(found["url"], found["sitemap"])


def _is_missing(error: Exception) -> bool:
    """The site answered that it has no such file."""
    return isinstance(error, DocumentFetchError) and error.status == 404


class Mapper:
    """Fast URL mapper: discovers all URLs on a site without full content extraction.

    ``warnings`` says what the last map_site() could not read.
    """

    def __init__(self, browser: BrowserManager):
        self.browser = browser
        self.scraper = Scraper(browser)
        self.warnings: List[str] = []

    async def chart_site(self, *args, **kwargs):
        """Alias for map_site — used by /v1/chart endpoint."""
        return await self.map_site(*args, **kwargs)

    async def map_site(
        self,
        url: str,
        search: Optional[str] = None,
        include_subdomains: bool = False,
        limit: int = 5000,
        sitemap: str = "include",
    ) -> List[str]:
        """
        The addresses of a site, sorted, from the links of the page and the sitemaps.

        Args:
            url: Starting URL
            search: Keep only URLs that contain this text
            include_subdomains: Include links to subdomains. "www." always belongs to the site
            limit: Maximum URLs to return
            sitemap: "include" (default) for both, "skip" for the page alone,
                "only" for the sitemaps alone

        Raises UnreadablePageError when the page cannot be read and no sitemap
        gave an address either, and for "only" when no sitemap could be read.
        When a part failed, ``warnings`` says so. A site without a sitemap is no failure.
        """
        self.warnings = []
        page: Optional[_Page] = None
        problem: Optional[UnreadablePageError] = None
        if sitemap != "only":
            try:
                page = await self._read_page(url)
            except UnreadablePageError as exc:
                problem = exc

        start = page.landed if page else url
        scope = _Scope.around(url, start, include_subdomains=include_subdomains)
        searched = (search or "").lower()

        def wanted(address: str) -> bool:
            return searched in address.lower() and scope.holds(address)

        found = {link for link in page.links if wanted(link)} if page else set()
        if sitemap != "skip":
            failure = await self._add_from_sitemaps(start, found, wanted, limit)
            if failure and sitemap == "only":
                raise UnreadablePageError(
                    f"No sitemap could be read: {own_words(failure, url)}", _map_exception_to_error_code(failure)
                )
        if problem:
            if not found:
                raise problem
            self.warnings.insert(0, f"The page itself could not be read, so these come from the sitemap: {problem}")
        return sorted(found)[:limit]

    async def _add_from_sitemaps(self, start: str, found: Set[str], wanted, limit: int) -> Optional[Exception]:
        """Add the wanted pages of the site's sitemaps to *found*, until there are *limit*.

        Returns the first failure when no sitemap could be read at all.
        """
        named, failure = await self._sitemaps_in_robots(start)
        any_read = False
        guess = urljoin(start, "/sitemap.xml")
        queue = list(dict.fromkeys([*named, guess]))
        seen, read, until = set(queue), 0, time.monotonic() + _SITEMAPS_SECONDS
        while queue and len(found) < limit and read < _MAX_SITEMAPS and time.monotonic() < until:
            size = min(_SITEMAPS_AT_ONCE, _MAX_SITEMAPS - read)
            batch, queue = queue[:size], queue[size:]
            read += len(batch)
            for address, answer in zip(batch, await asyncio.gather(*map(self._read_sitemap, batch))):
                if isinstance(answer, Exception):
                    if address in named or address != guess or not _is_missing(answer):
                        failure = failure or answer
                        self._warn(f"The sitemap {shown(address)} could not be read: {own_words(answer)}")
                    continue
                any_read = True
                found.update(page for page in (joined("", p) for p in answer.pages) if wanted(page))
                fresh = sorted(answer.sitemaps - seen)
                seen.update(fresh)
                queue += fresh
        if queue and len(found) < limit:
            self._warn(f"Only {read} sitemaps were read. {len(queue)} more are named")
        return None if any_read else failure

    def _warn(self, text: str) -> None:
        if len(self.warnings) < _MAX_WARNINGS:
            self.warnings.append(text)

    async def _fetch(self, address: str) -> bytes:
        """The file at an address. Raises DocumentError, or ValueError for a private address."""
        fetched = await fetch_file(
            address,
            timeout=_ONE_SITEMAP_SECONDS,
            allow_private=getattr(self.browser, "allow_private_network", False) is True,
            max_bytes=_MAX_SITEMAP_BYTES,
        )
        if fetched.status != 200:
            raise DocumentFetchError(f"HTTP {fetched.status}", fetched.status, fetched.url)
        return fetched.body

    async def _sitemaps_in_robots(self, start: str) -> Tuple[List[str], Optional[Exception]]:
        """The sitemaps that robots.txt names, and why it could not be read when it is there."""
        robots = urljoin(start, "/robots.txt")
        try:
            text = (await self._fetch(robots)).decode("utf-8", "replace")
        except (DocumentError, ValueError) as exc:
            if _is_missing(exc):
                return [], None
            self._warn(f"{shown(robots)} could not be read: {own_words(exc)}")
            return [], exc
        lines = (line.partition(":") for line in text.splitlines())
        named = [joined(robots, value.strip()) for name, _, value in lines if name.strip().lower() == "sitemap"]
        if not all(named):
            self._warn(f"{shown(robots)} names a sitemap at an address that cannot be read")
        return [address for address in named if address], None

    async def _read_sitemap(self, address: str) -> "_Sitemap | Exception":
        """What a sitemap names, or why it could not be read."""
        try:
            # A large file takes a second to parse, and other requests wait for the loop.
            return await asyncio.to_thread(_parse_sitemap, await self._fetch(address))
        except (DocumentError, ValueError) as exc:
            return exc

    async def _read_page(self, url: str) -> _Page:
        """The links of the whole page, menus too. Raises UnreadablePageError."""
        try:
            # The source is asked for as well, because a page without links
            # would otherwise count as one that gave nothing.
            data = await self.scraper.scrape(
                url=url, formats=[OutputFormat.LINKS, OutputFormat.RAW_HTML], only_main_content=False
            )
            require_page(data)
        except UnreadablePageError:
            raise
        except Exception as exc:
            logger.warning(f"No links from {shown(url)}: {own_words(exc)}")
            raise UnreadablePageError.because(exc, url) from exc
        metadata = data.metadata or {}
        landed = metadata.get("url") or url
        links = (joined(landed, link.strip()) for link in data.links or [] if link)
        return _Page(
            links={link for link in links if web_parts(link)},
            title=metadata.get("title") or "",
            status=int(metadata.get("status_code") or 200),
            landed=landed,
        )

    async def map_site_graph(
        self,
        start_url: str,
        include_subdomains: bool = False,
        limit: int = 500,
        max_depth: int = 3,
    ) -> CrawlGraph:
        """
        The pages of a site and the links between them, page by page from the start.

        No page further than *max_depth* links away is visited, and none once *limit*
        pages are known. A page that is known and was not visited has no title and
        no status. One that could not be read has a status and no title.

        Raises UnreadablePageError when the first page cannot be read.
        """
        start = await self._read_page(start_url)
        scope = _Scope.around(start_url, start.landed, include_subdomains=include_subdomains)
        nodes: Dict[str, PageNode] = {start_url: PageNode(url=start_url)}
        edges: List[PageEdge] = []
        queue = [start_url]
        visited = 0

        while queue:
            url = queue.pop(0)
            node = nodes[url]
            try:
                page = start if url == start_url else await self._read_page(url)
            except UnreadablePageError as exc:
                node.status_code = exc.status
                continue
            visited += 1
            node.title, node.status_code = page.title, page.status
            for link in sorted(filter(scope.holds, page.links)):
                if link == start.landed:
                    link = start_url  # The same page, often with only a slash more.
                if link not in nodes:
                    if len(nodes) >= limit:
                        continue
                    nodes[link] = PageNode(url=link, depth=node.depth + 1)
                    if node.depth < max_depth:
                        queue.append(link)
                edges.append(PageEdge(source=url, target=link))
            if len(nodes) >= limit:
                break

        return CrawlGraph(
            start_url=start_url,
            nodes=list(nodes.values()),
            edges=edges,
            total_discovered=len(nodes),
            total_crawled=visited,
        )
