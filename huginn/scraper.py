"""
Huginn Scraper — Single page content extraction.

The /v1/scrape endpoint engine. Uses BrowserManager to load a page,
execute optional actions, then extract content in requested formats.
"""

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union
from urllib.parse import urlparse

from . import official
from ._branding import ua
from .browser import BrowserManager, parse_wait_for
from .browser_places import is_browser_full
from .circuit_breaker import CircuitBreaker, CircuitOpenError, extract_domain, get_circuit_breaker
from .documents import (
    PDF_CONTENT_TYPE,
    DocumentError,
    DocumentFetchError,
    UnsupportedDocumentFormatError,
    UnsupportedDocumentOptionError,
    fetch_file,
    fetch_pdf,
    looks_like_pdf_url,
)
from .domain_rate_limiter import DomainRateLimiter, get_domain_rate_limiter
from .errors import (
    CertificateInvalidError,
    HuginnRuntimeError,
    HuginnValueError,
    certificate_refusal,
    is_own_fault,
    text_of,
)
from .models import OutputFormat, ScrapeData
from .page_actions import (
    ActionsMayBeDoneError,
    Progress,
    can_change_something,
    with_warning,
)
from .pdf import extract_pdf_text
from .proxy import proxy_server
from .security import refuse_credentials, validate_public_url
from .selector_memory import SelectorMemory, get_selector_memory
from .session_downloads import daemon_category
from .starsearch_scrape import (
    FileDownloadError,
    InvalidSelectorError,
    StarSearchEmptyPageError,
    _gives_nothing,
    _html_to_scrapedata,
    _needs_another_look,
    check_picked_elements,
)
from .utils import scrape_failure
from .web_address import own_words, shown, web_parts, without_credentials

logger = logging.getLogger(__name__)


class UnsupportedStarSearchOptionError(ValueError):
    """A request asked production StarSearch mode for an unimplemented control."""


class TurnTimeoutError(HuginnRuntimeError):
    """The page was not asked for: its site was asked too often already."""

    def __init__(self, domain: str, timeout: int) -> None:
        super().__init__(
            f"Huginn asks {domain} no more often than is polite, and this page had no turn within {timeout} ms"
        )


class UnsupportedRenderModeError(ValueError):
    """A request named a render mode that Huginn does not support."""


# ─── Mobile device emulation (Firecrawl parity) ────────────────────────────────
# iPhone 13 device descriptor for mobile=True. Matches the official
# playwright.devices["iPhone 13"] descriptor so behavior is identical whether
# we use Playwright's lookup or this hand-rolled fallback.
#
# We keep the dict at module level so it's looked up once at import time and
# re-used across all scrape() calls (no per-request device-table lookup).

_FALLBACK_IPHONE_DEVICE: Dict[str, Any] = {
    "is_mobile": True,
    "has_touch": True,
    "device_scale_factor": 3,
    "viewport": {"width": 390, "height": 844},
    "user_agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 Mobile/15E148 Safari/604.1"
    ),
    "is_ios": True,
    "locale": "en-US",
}

_MOBILE_DEVICE: Dict[str, Any] = _FALLBACK_IPHONE_DEVICE


# ─── Ad blocking (Firecrawl parity) ────────────────────────────────────────────
# Well-known ad network domains. When blockAds=True, the Scraper registers
# a Playwright route handler for each domain that aborts matching requests
# before they reach the page. Wildcard globs (**) match any path under the
# domain so ad creatives, beacons, and pixels are all caught.
#
# Sources: EasyPrivacy list, Firecrawl default, and the most common
# doubleclick / googlesyndication / amazon-aax / criteo endpoints.

_AD_DOMAINS: List[str] = [
    "**/doubleclick.net/**",
    "**/googlesyndication.com/**",
    "**/googleadservices.com/**",
    "**/googletagservices.com/**",
    "**/google-analytics.com/**",
    "**/googletagmanager.com/**",
    "**/adsystem.amazon.com/**",
    "**/amazon-adsystem.com/**",
    "**/criteo.com/**",
    "**/criteo.net/**",
    "**/outbrain.com/**",
    "**/taboola.com/**",
    "**/scorecardresearch.com/**",
    "**/adsrvr.org/**",
    "**/adnxs.com/**",
    "**/rubiconproject.com/**",
    "**/pubmatic.com/**",
    "**/openx.net/**",
    "**/moatads.com/**",
    "**/facebook.com/tr/**",
    "**/connect.facebook.net/**",
    "**/analytics.twitter.com/**",
    "**/ads.yahoo.com/**",
    "**/ads.linkedin.com/**",
    "**/adform.net/**",
]


# ─── Base64 image stripping (Firecrawl parity) ────────────────────────────────
# Matches `data:image/<type>;base64,<payload>` URIs. Captures the full URI
# so .sub("", md) strips it entirely. The payload is non-greedy and stops
# at any of: whitespace, ), ", ', <, >, end of string.
#
# Examples that match:
#   data:image/png;base64,iVBOR...
#   data:image/jpeg;base64,/9j/4AAQ...
#   data:image/svg+xml;base64,PHN2Zy...
#   data:image/webp;base64,UklGR...
#
# Examples that DO NOT match:
#   data:application/octet-stream;base64,XXXX (intentionally — only images)
#   data:text/plain,Hello (no ;base64 segment)

_BASE64_IMAGE_REGEX = re.compile(
    r"data:image/[a-zA-Z0-9+.\-]+;base64,[^\s\)\"'<>]+",
    re.IGNORECASE,
)


def _is_valid_http_url(url: str) -> bool:
    """Return True if `url` is a syntactically valid http(s) URL.

    Used by FlockRequest / batch_scrape to decide whether to skip an
    invalid URL (when ignoreInvalidURLs=True) or 422 the request.
    """
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    if not parsed.netloc:
        return False
    return True


class RenderMode(str, Enum):
    """Rendering mode for page content extraction."""
    AUTO = "auto"    # Detect automatically
    FULL = "full"    # Always use the configured full-browser path
    LIGHT = "light"  # Always use lightweight (one HTTP request)
    STARSEARCH = "starsearch"  # Force StarSearch and fail closed


# ── JS framework detection patterns ──────────────────────────────────────────

JS_INDICATOR_HEADERS = {
    "x-nextjs-cache", "x-nextjs-matched-path",
    "x-powered-by",  # Often reveals Next.js, Nuxt, etc.
    "cf-ray",         # Cloudflare
}

JS_INDICATOR_SERVER = {"cloudflare", "vercel", "netlify", "ampproject"}

JS_INDICATOR_PREFIXES = {"x-vercel", "x-next", "x-nuxt", "x-vite"}

# Very small HTML responses are likely SPA shells
MIN_CONTENT_FOR_STATIC = 2000  # bytes


def detect_render_mode(
    url: str,
    headers: Dict[str, str],
    force: Optional[RenderMode] = None,
) -> RenderMode:
    """Detect whether a page needs full browser rendering.

    Uses HTTP response headers and content-length to decide:
    - Static pages with substantial content → LIGHT
    - JS-heavy pages (SPA shells, Cloudflare, Next.js) → FULL
    - Force override if provided

    Args:
        url: The page URL (used to detect SPA patterns like hash routing).
        headers: HTTP response headers from the initial request.
        force: If set, overrides detection and returns this mode directly.

    Returns:
        RenderMode.LIGHT or RenderMode.FULL
    """
    if force is not None:
        return force

    # Check for JS framework indicators in headers
    header_keys_lower = {k.lower(): v for k, v in headers.items()}

    # Cloudflare-protected pages need full browser
    server = header_keys_lower.get("server", "").lower()
    if any(js_srv in server for js_srv in JS_INDICATOR_SERVER):
        return RenderMode.FULL

    # Check for JS framework header prefixes
    for h in headers:
        h_lower = h.lower()
        for prefix in JS_INDICATOR_PREFIXES:
            if h_lower.startswith(prefix):
                return RenderMode.FULL

    # Check for known JS framework headers
    for h in headers:
        if h.lower() in JS_INDICATOR_HEADERS:
            return RenderMode.FULL

    # Check content-length — very small HTML is likely a SPA shell
    content_length = header_keys_lower.get("content-length")
    if content_length:
        try:
            if int(content_length) < MIN_CONTENT_FOR_STATIC:
                return RenderMode.FULL
        except (ValueError, TypeError):
            pass

    # Check for non-HTML content types (PDF, etc.) that need full processing
    content_type = header_keys_lower.get("content-type", "").lower()
    if content_type and not content_type.startswith("text/html"):
        # Non-HTML content (PDF, images, etc.) requires full browser to handle
        return RenderMode.FULL

    # Check URL for SPA hash routing
    if "/#" in url:
        return RenderMode.FULL

    # Default: static content, use lightweight
    return RenderMode.LIGHT

# ── Retry configuration ──────────────────────────────────────────────────────

# How to read a site whose certificate is not valid.
_TO_SKIP_ASK = "Send skip_tls_verification: true to read it without the check"
_STARSEARCH_CHECKS = (
    "StarSearch always checks certificates. "
    "render_mode light can skip the check, and so can render_mode full on a server without StarSearch"
)

DEFAULT_MAX_RETRIES = 2  # Total attempts = max_retries + 1
RETRY_BACKOFFS = [1, 2, 4, 8, 16, 32]  # Seconds: exponential up to 32s


@dataclass(frozen=True)
class _Request:
    """What the caller asked of one page."""

    url: str
    formats: List[OutputFormat]
    headers: Optional[Dict[str, str]]
    wait_for: Optional[Union[int, str]]
    actions: Optional[List[dict]]
    include_tags: Optional[List[str]]
    exclude_tags: Optional[List[str]]
    only_main_content: bool
    timeout: int
    proxy: Optional[Dict[str, str]]
    max_retries: int
    scroll: bool
    skip_tls_verification: bool
    mobile: bool
    block_ads: bool
    remove_base64_images: bool
    change_tracking: bool
    cookies: Optional[Dict[str, str]]
    location: Optional[Dict[str, Any]]
    until: float  # The end of its time (time.monotonic).
    progress: Progress

    @property
    def can_go_around_the_browser(self) -> bool:
        """Cookies and a proxy belong to the browser's route, so a request with either is never sent around it."""
        return not (self.proxy or self.cookies or self.headers)

    @property
    def picks_elements(self) -> bool:
        return bool(self.actions or self.include_tags)

    @property
    def beyond_starsearch(self) -> List[str]:
        """The options that StarSearch does not have."""
        options = {
            "headers": self.headers,
            "mobile": self.mobile,
            "block_ads": self.block_ads,
        }
        return [name for name, wanted in options.items() if wanted]

    @property
    def beyond_light(self) -> List[str]:
        """The options that need a browser."""
        options = {
            "actions": self.actions,
            "cookies": self.cookies,
            "mobile": self.mobile,
            "block_ads": self.block_ads,
            "wait_for": self.wait_for,
            "scroll": self.scroll,
            "screenshot": OutputFormat.SCREENSHOT in (self.formats or []),
        }
        return [name for name, wanted in options.items() if wanted]

    @property
    def locale(self) -> Optional[str]:
        """The first language asked for."""
        languages = (self.location or {}).get("languages") or []
        return str(languages[0]) if languages else None


@dataclass
class _Missed:
    """What the ways to a page met that did not lead to it. The last way names it when it fails too."""

    download: Optional[DocumentFetchError] = None
    empty_status: Optional[int] = None


def _is_usable(page: Optional[ScrapeData]) -> bool:
    """True for a page with something to give, or with the news that the site blocked it."""
    if page is None:
        return False
    found = (page.markdown, page.html, page.raw_html, page.links, page.screenshot)
    return any(found) or bool((page.metadata or {}).get("blocked_by"))


def _render_mode(name: str) -> RenderMode:
    try:
        return RenderMode(name)
    except ValueError as exc:
        allowed = ", ".join(item.value for item in RenderMode)
        raise UnsupportedRenderModeError(f"Unsupported render_mode; expected one of: {allowed}") from exc


def classify_error(error: Exception) -> tuple:
    """Classify an error and return (error_type, http_status_code).

    Used to decide whether to retry and what status code to report.
    """
    msg = text_of(error).lower()

    # CAPTCHA / bot detection indicators (check message text first)
    captcha_indicators = [
        "captcha", "recaptcha", "hcaptcha", "please verify", "are you human",
        "verification required", "challenge", "blocked by", "automated access",
        "bot detected", "unusual traffic",
    ]
    for indicator in captcha_indicators:
        if indicator in msg:
            return ("captcha", 403)

    # Paywall / auth wall indicators
    paywall_indicators = [
        "subscribe", "subscription required", "login required", "sign in to",
        "premium content", "members only", "paywall",
    ]
    for indicator in paywall_indicators:
        if indicator in msg:
            return ("paywall", 402)

    if isinstance(error, asyncio.TimeoutError):
        return ("timeout", 408)
    if isinstance(error, (ConnectionRefusedError, ConnectionError, ConnectionResetError)):
        return ("connection", 502)
    if isinstance(error, OSError):
        return ("connection", 502)
    # 429 and 503 are retriable; 403/401/402 generally are not
    if "429" in msg or "too many requests" in msg:
        return ("rate_limited", 429)
    if "503" in msg or "service unavailable" in msg:
        return ("server_error", 503)
    if "502" in msg or "bad gateway" in msg:
        return ("server_error", 502)
    if "504" in msg or "gateway timeout" in msg:
        return ("server_error", 504)
    return ("unknown", 500)



def _unhealthy_status(status: int) -> bool:
    return status == 429 or status >= 500


def _refuse_socks(proxy: Optional[Dict[str, str]]) -> None:
    """Only the browsers can go through a SOCKS proxy, and a proxy that is set is never passed by."""
    if proxy and proxy_server(proxy).lower().startswith("socks"):
        raise UnsupportedRenderModeError(
            "A page cannot be fetched without a browser through a SOCKS proxy. Use another render_mode"
        )


def _bad_request(url: str, error: Exception) -> ScrapeData:
    return ScrapeData(metadata={"url": url, "error": own_words(error), "status_code": 400})


def _host_answered(error: Exception) -> bool:
    """True when the host is fine and only this page or request was unusable.

    Such an error doesn't count against the host's circuit breaker.
    """
    if isinstance(error, StarSearchEmptyPageError):
        return not _unhealthy_status(error.status or 200)
    if isinstance(error, DocumentFetchError):
        return error.status is not None and not _unhealthy_status(error.status)
    if daemon_category(error) in ("WaitForTimeout", "ElementNotFound"):
        return True  # The page came, without the element that was asked for.
    # A host that offers a file to save has answered, and so has one whose page was searched.
    return isinstance(error, (DocumentError, FileDownloadError, InvalidSelectorError))


def _host_not_asked(error: Exception) -> bool:
    """True when the request was refused here, before the site was asked for the page."""
    return is_browser_full(error) or isinstance(error, (UnsupportedStarSearchOptionError, UnsupportedRenderModeError, CertificateInvalidError))


# What the document reader can make. A PDF has no HTML, and the browser draws
# only an empty frame for one, so it has no picture either.
_DOCUMENT_FORMATS = {OutputFormat.MARKDOWN, OutputFormat.LINKS, OutputFormat.METADATA, OutputFormat.PDF}


def _counts_against_domain(result: Optional[ScrapeData]) -> bool:
    """Should this returned scrape result count as a failure for the domain breaker?

    The breaker is per host, so it should only trip on signs that the *host*
    is unhealthy or pushing back: 429 and 5xx. A 403 bot wall or a 404 is
    about one page, and counting those let a few broken product URLs block
    working pages on the same site. Exceptions are
    always counted by ``CircuitBreaker.call()``.
    """
    if result is None:
        return True
    metadata = result.metadata or {}
    if metadata.get("circuit_open"):
        return False
    try:
        # A page read through an API says nothing about the host that refused the browser.
        status = int(metadata.get("browser_status_code", metadata.get("status_code", 200)))
    except (TypeError, ValueError):
        return True
    return _unhealthy_status(status)


def _led_to(url: str, outcome: Union[ScrapeData, Exception, None]) -> Optional[str]:
    """The domain of another host that gave this outcome, when *url* redirected there."""
    if isinstance(outcome, ScrapeData):
        metadata = outcome.metadata or {}
        landed = metadata.get("url") if metadata.get("redirected") else None
    elif isinstance(outcome, StarSearchEmptyPageError):
        landed = outcome.final_url
    else:
        landed = getattr(outcome, "url", None) if isinstance(outcome, DocumentFetchError) else None
    there, here = web_parts(landed), web_parts(url)
    if there is None or here is None or there.hostname == here.hostname:
        return None
    return extract_domain(landed)


class Scraper:
    """Scrapes a single URL and returns content in requested formats.

    What it downloads without a browser goes through documents.fetch_file, which
    checks the address of each redirect.
    """

    def __init__(
        self,
        browser: BrowserManager,
        circuit_breaker: Optional[CircuitBreaker] = None,
        rate_limiter: Optional[DomainRateLimiter] = None,
        proxy_pool: Optional[List[Dict[str, str]]] = None,
    ):
        self.browser = browser
        self._cb = circuit_breaker
        self._rl = rate_limiter
        self._proxy_pool = proxy_pool or []
        self._cb_domain_failures: dict[str, int] = {}  # domain -> consecutive failures
        # ChangeTracker for /v1/scrape changeTracking=True. Lazily initialized
        # on first use; tests can override `self._change_tracker` directly.
        self._change_tracker = None  # type: ignore[assignment]
        # SelectorMemory for recording/returning successful CSS selectors.
        # Lazily initialized on first use; tests can override directly.
        self._selector_memory: Optional[SelectorMemory] = None

    @property
    def _allow_private(self) -> bool:
        return getattr(self.browser, "allow_private_network", False) is True

    async def _refuse_private_page(self, address: Any) -> None:
        """Raise ValueError when the browser went on to a private address. What it shows is then given to nobody."""
        if web_parts(address):
            await validate_public_url(
                address, allow_private=self._allow_private, resolve_dns=isinstance(self.browser, BrowserManager)
            )

    async def close(self) -> None:
        """Nothing stays open between two scrapes. Kept for the callers that close what they made."""

    async def scrape(
        self,
        url: str,
        formats: Optional[List[OutputFormat]] = None,
        headers: Optional[Dict[str, str]] = None,
        wait_for: Optional[Union[int, str]] = None,
        actions: Optional[List[dict]] = None,
        include_tags: Optional[List[str]] = None,
        exclude_tags: Optional[List[str]] = None,
        only_main_content: bool = True,
        timeout: int = 30000,
        proxy: Optional[Dict[str, str]] = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        scroll: bool = False,
        render_mode: str = "auto",
        skip_tls_verification: bool = False,
        summary: bool = False,
        mobile: bool = False,
        block_ads: bool = False,
        remove_base64_images: bool = False,
        change_tracking: bool = False,
        cookies: Optional[Dict[str, str]] = None,
        location: Optional[Dict[str, Any]] = None,
        timeout_covers_turn: bool = False,
    ) -> ScrapeData:
        """Scrape a single page with automatic retry on transient errors.

        Retries up to max_retries times with exponential backoff on timeout,
        connection, and server errors. Client errors (4xx) are not retried.
        *timeout* (milliseconds) is for all tries together, with the waits
        between them. TimeoutError when it is over.

        Per-domain rate limiting waits politely before requesting. A crawl has
        more pages than a site is asked for in a minute, so that wait is not part
        of *timeout*, unless *timeout_covers_turn* says that somebody waits for
        this one page. TurnTimeoutError when the turn does not come in time.
        The circuit breaker (if configured) prevents hammering domains that are
        returning persistent errors, protecting both the target and our resources.

        ``skip_tls_verification`` lets Playwright and the plain HTTP request read
        a site whose certificate is not valid. StarSearch always checks it.
        """
        refuse_credentials(url)
        await validate_public_url(
            url,
            allow_private=self._allow_private,
            resolve_dns=isinstance(self.browser, BrowserManager),
        )

        try:
            check_picked_elements(include_tags=include_tags, exclude_tags=exclude_tags)
        except InvalidSelectorError as bad:
            return _bad_request(url, bad)

        if formats is None:
            formats = [OutputFormat.MARKDOWN]

        domain = extract_domain(url)
        cb = self._cb or get_circuit_breaker()
        rl = self._rl or get_domain_rate_limiter()

        # 1. Rate limit: acquire token (waits if bucket empty)
        budget = max(1.0, timeout / 1000)
        try:
            wait_time = await asyncio.wait_for(rl.acquire_or_wait(domain), budget if timeout_covers_turn else None)
        except asyncio.TimeoutError as exc:
            raise TurnTimeoutError(domain, timeout) from exc
        if timeout_covers_turn:
            budget = max(1.0, budget - wait_time)
        if wait_time > 1.0:
            logger.info(f"Rate-limited on {domain}, waited {wait_time:.1f}s before scraping {shown(url)}")

        # 2. Circuit breaker check
        if cb.is_open(domain):
            logger.debug(f"Circuit open for {domain}, returning fast-fail for {shown(url)}")
            return ScrapeData(
                metadata={
                    "url": url,
                    "error": f"Circuit breaker open for {domain}. Site may be temporarily unavailable.",
                    "status_code": 503,
                    "circuit_open": True,
                }
            )

        progress = Progress()

        async def scrape_in_time() -> ScrapeData:
            reading = self._scrape_impl(
                url, formats, headers,
                wait_for, actions, include_tags, exclude_tags,
                only_main_content, int(budget * 1000), proxy, max_retries, scroll,
                render_mode, skip_tls_verification, summary, mobile,
                block_ads, remove_base64_images, change_tracking,
                cookies, location, progress,
            )
            try:
                return await asyncio.wait_for(reading, budget)
            except asyncio.TimeoutError as exc:
                raise asyncio.TimeoutError(f"No answer within {timeout} ms") from exc

        try:
            result = await self._ask_host(url, domain, cb, rl, scrape_in_time, include_tags)
        except Exception as exc:
            if progress.may_have_acted:
                timed_out = isinstance(exc, asyncio.TimeoutError)
                why = f"Request timed out after {timeout}ms" if timed_out else own_words(exc, url)
                raise ActionsMayBeDoneError(why, exc) from exc
            raise
        if progress.may_have_acted and (failure := scrape_failure(result)):
            result.metadata.update(error=with_warning(failure[1]), retryable=False)
        return result

    async def _ask_host(
        self,
        url: str,
        domain: str,
        cb: CircuitBreaker,
        rl: DomainRateLimiter,
        scrape_in_time: Callable[[], Awaitable[ScrapeData]],
        include_tags: Optional[List[str]],
    ) -> ScrapeData:
        """Read the page through the circuit breaker, and remember how its host answered."""
        # A host that redirected did answer, so a refusal after that belongs to the host it led to.
        try:
            result = await cb.call(
                domain,
                scrape_in_time,
                failure_if=lambda found: _counts_against_domain(found) and not _led_to(url, found),
                host_ok_if=lambda exc: _host_answered(exc) or bool(_led_to(url, exc)),
                not_asked_if=_host_not_asked,
            )
            if other := _led_to(url, result):
                await (cb.record_failure if _counts_against_domain(result) else cb.record_success)(other)

            # ── Layer 3 hooks: record outcome + selector memory ───────────
            # Adaptive throttling: record success so the rate multiplier
            # can recover from past failures.
            await rl.record_outcome(domain, success=True)

            # Selector memory: when the caller used include_tags and got a
            # non-error result, remember which selectors worked for this URL.
            # Next time the same URL is scraped without include_tags, we'll
            # surface them as suggestions in metadata.
            if include_tags and not scrape_failure(result):
                if self._selector_memory is None:
                    self._selector_memory = get_selector_memory()
                for sel in include_tags:
                    self._selector_memory.record_success(url, sel)
            # When include_tags is empty, provide suggestions from memory
            elif not include_tags and not scrape_failure(result):
                if self._selector_memory is None:
                    self._selector_memory = get_selector_memory()
                suggestions = self._selector_memory.get_suggestions(url, limit=3)
                if suggestions:
                    result.metadata["selector_hints"] = [
                        {"selector": sel, "score": round(score, 2)}
                        for sel, score in suggestions
                    ]

            return result
        except CircuitOpenError:
            return ScrapeData(
                metadata={
                    "url": url,
                    "error": f"Circuit breaker open for {domain}. Site may be temporarily unavailable.",
                    "status_code": 503,
                    "circuit_open": True,
                }
            )
        except InvalidSelectorError as bad:
            return _bad_request(url, bad)
        except Exception as exc:
            if is_own_fault(exc):
                logger.error("Reading %s ended in a fault of Huginn itself", shown(url), exc_info=True)
            if _host_not_asked(exc):
                raise  # So it is not slowed down either.
            if other := _led_to(url, exc):
                await (cb.record_success if _host_answered(exc) else cb.record_failure)(other)
                raise  # This host redirected, as it should.
            # cb.call() already counted this failure for the breaker. Callers
            # used to count it again here and once more in the router, so one
            # bad page counted three times toward the threshold.
            # Adaptive throttling: record failure so the rate multiplier
            # backs off for this domain.
            await rl.record_outcome(domain, success=False)
            raise

    async def _scrape_impl(
        self,
        url: str,
        formats: Optional[List[OutputFormat]],
        headers: Optional[Dict[str, str]],
        wait_for: Optional[Union[int, str]],
        actions: Optional[List[dict]],
        include_tags: Optional[List[str]],
        exclude_tags: Optional[List[str]],
        only_main_content: bool,
        timeout: int,
        proxy: Optional[Dict[str, str]],
        max_retries: int,
        scroll: bool,
        render_mode: str,
        skip_tls_verification: bool,
        summary: bool = False,
        mobile: bool = False,
        block_ads: bool = False,
        remove_base64_images: bool = False,
        change_tracking: bool = False,
        cookies: Optional[Dict[str, str]] = None,
        location: Optional[Dict[str, Any]] = None,
        progress: Optional[Progress] = None,
    ) -> ScrapeData:
        """Try the ways to the page in their order. Called through the circuit breaker."""
        request = _Request(
            url=url,
            formats=formats,
            headers=headers,
            wait_for=wait_for,
            actions=actions,
            include_tags=include_tags,
            exclude_tags=exclude_tags,
            only_main_content=only_main_content,
            timeout=timeout,
            proxy=proxy,
            max_retries=max_retries,
            scroll=scroll,
            skip_tls_verification=skip_tls_verification,
            mobile=mobile,
            block_ads=block_ads,
            remove_base64_images=remove_base64_images,
            change_tracking=change_tracking,
            cookies=cookies,
            location=location,
            until=time.monotonic() + timeout / 1000,
            progress=progress or Progress(),
        )
        mode = _render_mode(render_mode)
        only_starsearch = self._must_use_starsearch(mode)
        if mode != RenderMode.LIGHT and only_starsearch and request.beyond_starsearch:
            raise UnsupportedStarSearchOptionError(
                "StarSearch does not yet support: " + ", ".join(request.beyond_starsearch)
            )

        missed = _Missed()
        if pdf := await self._download_named_pdf(request, missed):
            return await self._finished(request, pdf, backend="document")
        if mode == RenderMode.LIGHT:
            return await self._read_without_browser(request)
        if not request.beyond_starsearch:
            page = await self._read_with_starsearch(request, missed, only_starsearch)
            if page:
                return page
        if only_starsearch:
            raise HuginnRuntimeError("StarSearch production path could not serve the request")
        return await self._read_with_playwright(request, missed)

    def _must_use_starsearch(self, mode: RenderMode) -> bool:
        """True when no other browser may stand in: a failure of StarSearch must not become a less protected request."""
        if mode == RenderMode.STARSEARCH:
            return True
        is_backend = getattr(self.browser, "backend", "playwright") == "starsearch"
        return is_backend and not getattr(self.browser, "allow_playwright_fallback", True)

    async def _download_named_pdf(self, request: _Request, missed: _Missed) -> Optional[ScrapeData]:
        """The text of a PDF whose address says that it is one. Chromium shows a PDF in a viewer with no HTML."""
        if not (request.can_go_around_the_browser and looks_like_pdf_url(request.url)):
            return None
        try:
            return await self._scrape_pdf(
                request.url,
                request.formats,
                request.timeout,
                picks_elements=request.picks_elements,
                skip_tls_verification=request.skip_tls_verification,
            )
        except DocumentFetchError as exc:
            if exc.status and _unhealthy_status(exc.status):
                raise  # The host wants to be left alone.
            # The browser may still reach it.
            logger.info(f"No direct download from {extract_domain(request.url)}: {type(exc).__name__}")
            missed.download = exc
            return None

    async def _read_without_browser(self, request: _Request) -> ScrapeData:
        """Light mode. No browser stands in for a fetch that was asked for by name."""
        if request.beyond_light:
            raise UnsupportedRenderModeError(
                "render_mode light uses no browser, so it has no " + ", ".join(request.beyond_light)
            )
        try:
            page = await self.lightweight_scrape(
                request.url,
                request.formats,
                request.only_main_content,
                request.timeout,
                request.headers,
                request.include_tags,
                request.exclude_tags,
                request.proxy,
                request.skip_tls_verification,
            )
        except CertificateInvalidError as refused:
            refused.advice = _TO_SKIP_ASK
            raise
        return await self._finished(request, page, backend="light")

    async def _read_with_starsearch(
        self, request: _Request, missed: _Missed, only_starsearch: bool
    ) -> Optional[ScrapeData]:
        """Read the page in StarSearch's browser. None when another browser may try.

        With *only_starsearch* every failure is raised.
        """
        url = request.url
        page: Optional[ScrapeData] = None
        try:
            page = await self._ask_starsearch(request)
            if not _is_usable(page):
                raise HuginnRuntimeError("StarSearch returned no usable content")
            if official := await self._read_blocked_page_officially(request, page):
                return await self._finished(request, official, backend="official_api")
            logger.info(f"Scraped {shown(url)} via StarSearch (anti-detect)")
            return await self._finished(request, page, backend="starsearch")
        except StarSearchEmptyPageError as empty:
            if request.progress.may_have_acted:
                raise
            return await self._read_empty_page_as_pdf(request, empty, missed, only_starsearch)
        except InvalidSelectorError:
            raise  # It is as wrong in another browser.
        except CertificateInvalidError as refused:
            refused.advice = _STARSEARCH_CHECKS if request.skip_tls_verification else ""
            raise  # Playwright could skip the check, so it is not asked.
        except FileDownloadError as download:
            # Playwright would be offered the same file, so no other browser
            # is tried. A direct download that failed before is named too.
            logger.info(f"{shown(url)} is a file download: no page to read, no other browser asked")
            if missed.download is None:
                raise
            raise FileDownloadError(url, missed.download) from download
        except Exception as e:
            # After a refusal no other browser asks the same host.
            refused = page is not None and (page.metadata or {}).get("status_code") == 429
            if only_starsearch or refused or request.progress.may_have_acted:
                raise
            if text_of(e) == "StarSearch TCP is not configured":
                logger.warning("StarSearch is not configured (set HUGINN_STARSEARCH_TCP); using Playwright")
            else:
                logger.warning(
                    f"StarSearch scrape failed for {shown(url)}: {own_words(e)}, falling back to Playwright",
                    exc_info=is_own_fault(e),
                )
            return None

    async def _ask_starsearch(self, request: _Request) -> Optional[ScrapeData]:
        from . import starsearch_scrape

        if not starsearch_scrape.tcp_addr():
            raise HuginnRuntimeError("StarSearch TCP is not configured")
        return await starsearch_scrape.scrape(
            request.url,
            formats=request.formats,
            only_main_content=request.only_main_content,
            timeout=max(1.0, request.until - time.monotonic()),
            retries=request.max_retries + 1,
            actions=request.actions,
            wait_for=request.wait_for,
            scroll=request.scroll,
            include_tags=request.include_tags,
            exclude_tags=request.exclude_tags,
            cookies=request.cookies,
            proxy=request.proxy,
            locale=request.locale or "en-US",
            allow_private_network=self._allow_private,
            progress=request.progress,
        )

    async def _read_blocked_page_officially(self, request: _Request, page: ScrapeData) -> Optional[ScrapeData]:
        """The text from the site's own API, when the site blocked the browser and the text alone will do."""
        # The API knows the whole text, not what a click or a selector
        # would leave of it, and its wording is no change of the page.
        needs_the_page = request.picks_elements or request.exclude_tags or request.change_tracking
        is_blocked = (page.metadata or {}).get("blocked_by")
        if not is_blocked or needs_the_page or not request.can_go_around_the_browser:
            return None
        return await self._read_officially(request.url, request.formats, page)

    async def _read_empty_page_as_pdf(
        self, request: _Request, empty: StarSearchEmptyPageError, missed: _Missed, only_starsearch: bool
    ) -> Optional[ScrapeData]:
        """Try an empty page as a PDF. None when it is none, and another browser may try.

        Many PDF addresses do not end in .pdf (arxiv.org/pdf/1706.03762).
        """
        # An empty error page is no sign of one, and asking again would not help.
        may_be_document = request.can_go_around_the_browser and (empty.status or 200) < 400
        was_tried = looks_like_pdf_url(request.url) and empty.final_url == request.url
        if may_be_document and not was_tried:
            try:
                pdf = await self._scrape_pdf(
                    empty.final_url,
                    request.formats,
                    request.timeout,
                    source_url=request.url,
                    picks_elements=request.picks_elements,
                    skip_tls_verification=request.skip_tls_verification,
                )
                missed.download = None
            except DocumentFetchError as exc:
                pdf, missed.download = None, exc
            if pdf:
                return await self._finished(request, pdf, backend="document")
        failed = missed.download
        wants_rest = bool(failed and _unhealthy_status(failed.status or 200))
        if failed and may_be_document and (only_starsearch or wants_rest):
            raise DocumentFetchError(
                f"{own_words(empty)}. {own_words(failed)}", failed.status, failed.url or empty.final_url
            ) from failed
        if only_starsearch or _unhealthy_status(empty.status or 200):
            raise empty
        missed.empty_status = empty.status if (empty.status or 0) >= 400 else None
        logger.warning(f"{text_of(empty)}, falling back to Playwright")
        return None

    async def _read_with_playwright(self, request: _Request, missed: _Missed) -> ScrapeData:
        """Read the page in Playwright's browser, and try again after an error that may pass."""
        proxy = request.proxy
        for attempt in range(request.max_retries + 1):
            context, answered = None, 0
            try:
                context = await self._new_context(request, proxy)
                page = await self._open_page(context, request, proxy)
                arrived = await self.browser.navigate(page, request.url)
                # Read now: another request may put its own there during the next wait.
                answered, landed = self.browser.last_status_code, getattr(self.browser, "last_url", None)
                await self._refuse_private_page(landed)
                if not arrived:
                    return self._failed_navigation(request.url, answered, landed, missed)
                if pdf := await self._pdf_in_viewer(page, request, proxy):
                    return pdf
                await self._act_on_page(page, request)
                await self._refuse_private_page(page.url)
                result = await self._formats_of_page(page, request, answered or 200)
                await self._refuse_private_page(page.url)  # It can move on by itself while it is read.
                return await self._finished(request, result, backend="playwright")
            except HuginnValueError:
                raise  # The rules refuse the address, and would again.
            except CertificateInvalidError as refused:
                refused.advice = _TO_SKIP_ASK
                raise
            except Exception as e:
                error_type, status = classify_error(e)
                logger.warning(
                    f"Scrape attempt {attempt + 1}/{request.max_retries + 1} failed for {shown(request.url)}: {error_type} ({status})"
                )
                timed_out = isinstance(e, asyncio.TimeoutError)
                final = error_type in ("captcha", "paywall", "client_error") and not timed_out
                if final or attempt == request.max_retries or request.progress.may_have_acted:
                    said = "Request timed out" if timed_out else own_words(e, request.url)
                    if timed_out:
                        status = 408
                    elif answered and answered >= 400:
                        status = answered  # The site's own word, and not a guess from the error.
                    return ScrapeData(
                        metadata={"url": request.url, "error": said, "status_code": status, "error_type": error_type}
                    )
                if self._proxy_pool:
                    proxy = self._proxy_pool[attempt % len(self._proxy_pool)]
                    logger.info(f"Rotating to proxy {proxy.get('server', 'unknown')} for retry")
                # A host that wants fewer requests gets a longer pause.
                pause = attempt + 1 if error_type == "rate_limited" and not timed_out else attempt
                backoff = RETRY_BACKOFFS[min(pause, len(RETRY_BACKOFFS) - 1)]
                logger.info(f"Retrying in {backoff}s...")
                await asyncio.sleep(backoff)
            finally:
                if context:
                    try:
                        await context.close()
                    except Exception:
                        pass

        # Only a negative number of retries leads here.
        return ScrapeData(metadata={"url": request.url, "error": "Nothing was tried", "status_code": 500})

    async def _new_context(self, request: _Request, proxy: Optional[Dict[str, str]]) -> Any:
        options: Dict[str, Any] = {
            "proxy": proxy,
            "device": _MOBILE_DEVICE if request.mobile else None,
            "ignore_https_errors": request.skip_tls_verification,
        }
        if request.locale:
            options["locale"] = request.locale
        return await self.browser.new_context(**options)

    async def _open_page(self, context: Any, request: _Request, proxy: Optional[Dict[str, str]]) -> Any:
        """A page with the cookies, headers, timeout and ad blocking of the request, before it goes anywhere."""
        page = await self.browser.new_page(context)
        if request.cookies:
            parsed_url = urlparse(request.url)
            cookie_url = f"{parsed_url.scheme}://{parsed_url.netloc}"
            await context.add_cookies([
                {"name": name, "value": value, "url": cookie_url}
                for name, value in request.cookies.items()
            ])
        if request.block_ads:
            async def _abort_route(route):
                await route.abort()
            for pattern in _AD_DOMAINS:
                # MagicMock-based tests don't await page.route(); in real
                # Playwright the call returns a coroutine, so we await it.
                route_call = page.route(pattern, _abort_route)
                if asyncio.iscoroutine(route_call):
                    await route_call
        if request.headers:
            await self.browser.send_headers_to_one_site(page, request.url, request.headers, proxy)
        # set_default_timeout is sync in Playwright; suppress mock coroutine warning
        result = page.set_default_timeout(request.timeout)
        if asyncio.iscoroutine(result):
            await result
        return page

    def _failed_navigation(self, url: str, status: int, landed: Optional[str], missed: _Missed) -> ScrapeData:
        """The answer when the browser did not get the page: the site's own HTTP error when there is one."""
        if isinstance(status, int) and status >= 400:
            known = web_parts(landed) is not None
            landed = without_credentials(landed) if known else None
            return ScrapeData(metadata={
                "url": landed if known else url,
                "source_url": url,
                "redirected": landed != url if known else None,
                "status_code": status,
                "error": f"HTTP {status}",
                "backend": "playwright",
            })
        reason = f"Navigation failed. {missed.download}" if missed.download else "Navigation failed"
        # 500 only means that nobody answered at all.
        status = (missed.download and missed.download.status) or missed.empty_status or 500
        return ScrapeData(metadata={"url": url, "status_code": status, "error": reason, "backend": "playwright"})

    async def _pdf_in_viewer(self, page: Any, request: _Request, proxy: Optional[Dict[str, str]]) -> Optional[ScrapeData]:
        """The text of the PDF that the browser shows, or None when it is a page or cannot be read."""
        url = request.url
        try:
            try:
                content_type = await page.evaluate("() => document.contentType || ''") or ""
            except Exception:
                content_type = ""
            if not (url.lower().endswith(".pdf") or "application/pdf" in content_type):
                return None
            logger.info(f"PDF detected for {shown(url)}, using PDF extractor")
            _refuse_socks(proxy)
            sent = dict(request.headers or {})
            if request.cookies:
                sent["Cookie"] = "; ".join(f"{name}={value}" for name, value in request.cookies.items())
            file = await fetch_file(
                url,
                allow_private=self._allow_private,
                callers_headers=sent,  # They stay with the site they were given for.
                proxy=proxy,
                skip_tls_verification=request.skip_tls_verification,
            )
            if file.status != 200:
                return None
            return ScrapeData(
                markdown=await extract_pdf_text(file.body),
                metadata={
                    "url": url,
                    "title": url.split("/")[-1],
                    "status_code": file.status,
                    "content_type": "pdf",
                },
            )
        except HuginnValueError:
            raise
        except Exception as e:
            logger.warning(f"PDF extraction attempt failed for {shown(url)}: {own_words(e)}")
            return None

    async def _act_on_page(self, page: Any, request: _Request) -> None:
        """Wait, act and scroll as the caller asked, before the page is read."""
        if request.wait_for:
            strategy, value = parse_wait_for(request.wait_for)
            await self.browser.smart_wait(page, strategy, value, timeout_ms=request.timeout)
        for action in request.actions or []:
            request.progress.may_have_acted |= can_change_something(action)
            await self.browser.execute_actions(page, [action])
        if request.scroll:
            await self.browser.auto_scroll(page)

    async def _formats_of_page(self, page: Any, request: _Request, status: int) -> ScrapeData:
        content = await self.browser.extract_content(page)
        await self._refuse_private_page(content.get("url"))  # It can have moved away again since.
        result = ScrapeData(metadata={
            "url": content.get("url", request.url),
            "title": content.get("title", ""),
            "description": content.get("description", ""),
            "language": content.get("language", "en"),
            "status_code": status,
        })
        for fmt in request.formats:
            if fmt == OutputFormat.MARKDOWN:
                result.markdown = await self.browser.to_markdown(page, content)
            elif fmt == OutputFormat.HTML:
                result.html = await self.browser.to_html(page, only_main=request.only_main_content)
            elif fmt == OutputFormat.RAW_HTML:
                result.raw_html = await page.content()
            elif fmt == OutputFormat.SCREENSHOT:
                result.screenshot = await self.browser.take_screenshot(page)
            elif fmt == OutputFormat.LINKS:
                result.links = await self.browser.get_links(page, base_url=request.url)
        if request.include_tags or request.exclude_tags:
            result = await self._filter_tags(page, result, request.include_tags, request.exclude_tags)
        # Truncate very long content to prevent memory issues
        if result.markdown and len(result.markdown) > 500_000:
            logger.warning(f"Truncating large markdown content ({len(result.markdown)} chars)")
            result.markdown = result.markdown[:500_000]
        return result

    async def _finished(self, request: _Request, page: ScrapeData, backend: str) -> ScrapeData:
        """The page with the changes to its text that the caller asked for."""
        return await self._postprocess_result(
            request.url, page, request.remove_base64_images, request.change_tracking, backend=backend
        )

    async def _postprocess_result(
        self,
        url: str,
        result: ScrapeData,
        remove_base64_images: bool,
        change_tracking: bool,
        backend: str,
    ) -> ScrapeData:
        """Apply output transforms consistently across every renderer."""
        result.metadata = {**(result.metadata or {}), "backend": backend}
        if remove_base64_images and result.markdown:
            result.markdown = _BASE64_IMAGE_REGEX.sub("", result.markdown)
        if change_tracking and result.markdown:
            if self._change_tracker is None:
                from .change_tracker import get_change_tracker
                self._change_tracker = get_change_tracker()
            result.change_tracking = await self._change_tracker.check_and_store(
                url, result.markdown
            )
        return result

    async def _filter_tags(
        self,
        page,
        result: ScrapeData,
        include_tags: Optional[List[str]],
        exclude_tags: Optional[List[str]],
    ) -> ScrapeData:
        """Filter HTML content based on include/exclude tag selectors."""
        if include_tags:
            # Keep only elements matching include selectors
            filtered_html = await page.evaluate("""(selectors) => {
                const results = [];
                for (const sel of selectors) {
                    document.querySelectorAll(sel).forEach(el => {
                        results.push(el.outerHTML);
                    });
                }
                return results.join('\\n');
            }""", include_tags)
            if result.html:
                result.html = filtered_html
            if result.markdown:
                # Re-convert the filtered HTML
                result.markdown = await page.evaluate("""(selectors) => {
                    const results = [];
                    for (const sel of selectors) {
                        document.querySelectorAll(sel).forEach(el => {
                            results.push(el.textContent);
                        });
                    }
                    return results.join('\\n\\n');
                }""", include_tags)

        if exclude_tags:
            # Remove elements matching exclude selectors
            if result.html:
                filtered_html = await page.evaluate("""(selectors) => {
                    const clone = document.querySelector('main') ||
                                 document.querySelector('article') ||
                                 document.body;
                    const el = clone.cloneNode(true);
                    for (const sel of selectors) {
                        el.querySelectorAll(sel).forEach(e => e.remove());
                    }
                    return el.innerHTML;
                }""", exclude_tags)
                result.html = filtered_html

        return result

    async def _read_officially(
        self, url: str, formats: Optional[List[OutputFormat]], blocked: ScrapeData
    ) -> Optional[ScrapeData]:
        """The same page from its site's own API, or None when that has no text.

        Only used after the site refused the browser, and the metadata says so.
        The browser must have been refused on that page. When *url* led to another
        one, the text belongs to the address where the browser ended up.
        The API gives text, so other formats are named in
        ``metadata.unsupported_formats``. A request without markdown stays refused.
        """
        wanted = formats or [OutputFormat.MARKDOWN]
        refusal = blocked.metadata or {}
        # An address that the browser did not report may be another page.
        landed = refusal.get("url") if refusal.get("url_reported") else None
        read = official.reader_for(landed) if landed and OutputFormat.MARKDOWN in wanted else None
        if read is None:
            return None
        try:
            page = await read()
        except official.OfficialSourceError as exc:
            logger.warning(f"The official API for {extract_domain(landed)} gave nothing: {type(exc).__name__}")
            return None
        metadata: Dict[str, Any] = {
            "url": landed,
            "source_url": url,
            "redirected": landed != url,
            "title": page.title,
            "status_code": 200,
            "status_code_reported": False,
            "render_mode": "official_api",
            "official_source": page.source,
            "browser_blocked_by": refusal.get("blocked_by"),
            "browser_status_code": refusal.get("status_code", 403),
        }
        unsupported = [fmt.value for fmt in wanted if fmt not in (OutputFormat.MARKDOWN, OutputFormat.METADATA)]
        if unsupported:
            metadata["unsupported_formats"] = unsupported
        if page.notes:
            metadata["notes"] = list(page.notes)
        return ScrapeData(markdown=page.markdown, metadata=metadata)

    async def _scrape_pdf(
        self,
        url: str,
        formats: Optional[List[OutputFormat]],
        timeout: int,
        *,
        source_url: Optional[str] = None,
        picks_elements: bool = False,
        skip_tls_verification: bool = False,
    ) -> Optional[ScrapeData]:
        """Read *url* as a PDF, or return None when it is something else.

        Raises DocumentFetchError when the file does not arrive, and DocumentError
        for a PDF that has no readable text, or when none of *formats* can be made
        from a PDF. Formats that are missing from a mixed request are named in
        ``metadata.unsupported_formats``. With *picks_elements* a PDF is refused:
        it has nothing to click or select. Leaving elements out changes nothing in it.
        """
        found = await fetch_pdf(
            url,
            timeout=max(1.0, timeout / 1000),
            allow_private=self._allow_private,
            skip_tls_verification=skip_tls_verification,
        )
        if not found:
            return None
        fetched, pdf = found
        if picks_elements:
            raise UnsupportedDocumentOptionError(
                f"{shown(fetched.url)} is a PDF. actions and include_tags need a web page"
            )
        wanted = formats or [OutputFormat.MARKDOWN]
        unsupported = [fmt.value for fmt in wanted if fmt not in _DOCUMENT_FORMATS]
        if len(unsupported) == len(wanted):
            raise UnsupportedDocumentFormatError(
                f"{shown(fetched.url)} is a PDF. It can be read as markdown, links or pdf, "
                f"not as {', '.join(unsupported)}"
            )
        source = source_url or url
        metadata: Dict[str, Any] = {
            "url": fetched.url,
            "source_url": source,
            "redirected": fetched.url != source,
            "title": pdf.title,
            "status_code": fetched.status,
            "status_code_reported": True,
            "content_type": PDF_CONTENT_TYPE,
            "render_mode": "document",
            "page_count": pdf.page_count,
        }
        if pdf.pages_without_text:
            metadata["pages_without_text"] = pdf.pages_without_text
        if unsupported:
            metadata["unsupported_formats"] = unsupported
        return ScrapeData(
            markdown=pdf.markdown if OutputFormat.MARKDOWN in wanted else None,
            links=pdf.links if OutputFormat.LINKS in wanted else None,
            pdf_text=pdf.markdown if OutputFormat.PDF in wanted else None,
            metadata=metadata,
        )

    async def lightweight_scrape(
        self,
        url: str,
        formats: Optional[List[OutputFormat]] = None,
        only_main_content: bool = True,
        timeout: int = 15000,
        headers: Optional[Dict[str, str]] = None,
        include_tags: Optional[List[str]] = None,
        exclude_tags: Optional[List[str]] = None,
        proxy: Optional[Dict[str, str]] = None,
        skip_tls_verification: bool = False,
    ) -> ScrapeData:
        """Read a page with one HTTP request and no browser. Much faster for a static page.

        An HTTP error is in ``metadata.status_code``. Raises StarSearchEmptyPageError
        for a page that holds nothing of what was asked for, and TimeoutError.
        """
        formats = formats or [OutputFormat.MARKDOWN]
        own_headers = {
            "User-Agent": ua(),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        _refuse_socks(proxy)
        try:
            file = await fetch_file(
                url,
                timeout=max(1.0, timeout / 1000),
                allow_private=self._allow_private,
                headers=own_headers,
                callers_headers=headers,
                proxy=proxy,
                with_error_pages=True,
                skip_tls_verification=skip_tls_verification,
            )
        except DocumentFetchError as exc:
            if isinstance(exc.__cause__, asyncio.TimeoutError):
                raise asyncio.TimeoutError(f"No answer within {timeout} ms") from exc
            if refused := certificate_refusal(exc.__cause__ or exc):
                raise refused from exc
            raise
        html = file.text
        result = await asyncio.to_thread(
            _html_to_scrapedata,
            html,
            url,
            formats,
            only_main_content,
            include_tags=include_tags,
            exclude_tags=exclude_tags,
            final_url=file.url,
            status_code=file.status,
            render_mode="light",
        )
        is_blank = await asyncio.to_thread(_needs_another_look, html)
        if _gives_nothing(result, formats, is_blank=is_blank, picked=include_tags or exclude_tags):
            raise StarSearchEmptyPageError(url, file.url, file.status, reader="The fetch without a browser")
        return result
