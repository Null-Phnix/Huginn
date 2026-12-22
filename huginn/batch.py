"""Scrape a list of addresses together. Behind /v1/flock and the jobs of /v1/batch/scrape."""

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Dict, List

from .browser import BrowserManager
from .cache import cache_scrape_result, get_cached_scrape_result
from .circuit_breaker import extract_domain, get_circuit_breaker
from .config import HuginnConfig
from .errors import is_own_fault, text_of
from .models import ErrorCode, FlockRequest, FlockResultItem, OutputFormat
from .proxy import ProxyUnavailable
from .scraper import Scraper, _is_valid_http_url
from .utils import (
    EGRESS_CACHE_CONTRACT,
    _map_exception_to_error_code,
    attach_egress_metadata,
    failure_code,
    get_proxy_provider,
    proxy_failure_likely,
    scrape_failure,
)
from .web_address import own_words

logger = logging.getLogger(__name__)

PAGES_AT_ONCE = 5


@dataclass
class BatchResult:
    """What each address gave, in the order they were asked for."""

    items: List[FlockResultItem]
    warnings: List[str] = field(default_factory=list)

    @property
    def succeeded(self) -> int:
        return sum(item.success for item in self.items)

    @property
    def partial(self) -> bool:
        return 0 < self.succeeded < len(self.items)


async def scrape_batch(req: FlockRequest, browser: BrowserManager, config: HuginnConfig) -> BatchResult:
    """Scrape every address of the request. One that fails does not stop the others."""
    batch = _Batch(req, browser, config)
    pages = [asyncio.create_task(batch.scrape_one(url)) for url in req.urls]
    try:
        await asyncio.wait(pages)
    finally:
        # Once only: a second cancel would cut off the closing of a page.
        for page in pages:
            page.cancel()
        await asyncio.gather(*pages, return_exceptions=True)
        await batch.scraper.close()
    return BatchResult([page.result() for page in pages], batch.warnings)


class _Batch:
    """What the pages of one batch share."""

    def __init__(self, req: FlockRequest, browser: BrowserManager, config: HuginnConfig):
        self.req = req
        self.formats = req.formats or [OutputFormat.MARKDOWN]
        self.proxies = get_proxy_provider(config)
        self.breaker = get_circuit_breaker()
        self.scraper = Scraper(browser, self.breaker)
        self.places = asyncio.Semaphore(PAGES_AT_ONCE)
        self.warnings: List[str] = []
        self.cache_context: Dict[str, Any] = {
            **req.model_dump(mode="json", by_alias=True, exclude_none=True, exclude={"urls", "formats"}),
            "_egress": self.proxies.cache_identity(),
            "_egress_contract": EGRESS_CACHE_CONTRACT,
        }

    async def scrape_one(self, url: str) -> FlockResultItem:
        try:
            return await self._scrape(url)
        except Exception as e:
            logger.error("A page of a batch failed: %s", own_words(e), exc_info=is_own_fault(e))
            return _failed(url, own_words(e, url), _map_exception_to_error_code(e))

    async def _scrape(self, url: str) -> FlockResultItem:
        if not _is_valid_http_url(url):
            if self.req.ignore_invalid_urls:
                self.warnings.append(f"Skipped invalid URL: {url}")
            return _failed(url, f"Invalid URL (bad scheme or missing host): {url}", ErrorCode.INVALID_URL)
        async with self.places:
            domain = extract_domain(url)
            if self.breaker.is_open(domain):
                self.warnings.append(f"Skipped {url}: circuit breaker open")
                return _failed(url, f"Circuit breaker open for {domain}", ErrorCode.CIRCUIT_OPEN)
            cached = await get_cached_scrape_result(url, self.formats, extra=self.cache_context)
            if cached:
                return FlockResultItem(url=url, success=True, data=cached, cached=True)
            return await self._read(url, domain)

    async def _read(self, url: str, domain: str) -> FlockResultItem:
        """Read a page through a proxy, when there is one, and tell the proxy how it went."""
        lease = None
        try:
            lease = self.proxies.acquire(session_key=domain)
            data = await self.scraper.scrape(
                url=url,
                formats=self.req.formats,
                include_tags=self.req.include_tags,
                exclude_tags=self.req.exclude_tags,
                only_main_content=self.req.only_main_content,
                timeout=self.req.timeout,
                proxy=lease.as_browser_proxy(),
            )
            failure = scrape_failure(data)
            if failure:
                status, message = failure
                if proxy_failure_likely(status, message):
                    lease.report_failure(message)
                return _failed(url, message, failure_code(data, status), data=data)
            lease.report_success()
            attach_egress_metadata(data, self.proxies, lease)
            if data.markdown or data.html or data.raw_html or data.links or data.screenshot:
                await cache_scrape_result(url, self.formats, data, extra=self.cache_context)
            return FlockResultItem(url=url, success=True, data=data)
        except asyncio.TimeoutError:
            message = f"timed out after {self.req.timeout}ms"
            if lease:
                lease.report_failure(message)
            return _failed(url, f"Request {message}", ErrorCode.TIMEOUT)
        except ProxyUnavailable as e:
            return _failed(url, own_words(e, url), ErrorCode.SERVICE_UNAVAILABLE)
        except Exception as e:
            if lease and proxy_failure_likely(message=text_of(e)):
                lease.report_failure(own_words(e))
            return _failed(url, own_words(e, url), _map_exception_to_error_code(e))


def _failed(url: str, error: str, code: ErrorCode, data=None) -> FlockResultItem:
    return FlockResultItem(url=url, success=False, data=data, error=error, error_code=code)
