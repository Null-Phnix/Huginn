"""
Huginn Scraper — Single page content extraction.

The /v1/scrape endpoint engine. Uses BrowserManager to load a page,
execute optional actions, then extract content in requested formats.
"""

import asyncio
import logging
import re
from enum import Enum
from typing import Any, Dict, List, Optional, Union
from urllib.parse import urlparse

import httpx
import markdownify
from bs4 import BeautifulSoup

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
    fetch_pdf,
    looks_like_pdf_url,
)
from .domain_rate_limiter import DomainRateLimiter, get_domain_rate_limiter
from .errors import CertificateInvalidError, HuginnRuntimeError, certificate_refusal, text_of
from .models import OutputFormat, ScrapeData
from .pdf import extract_pdf_text
from .selector_memory import SelectorMemory, get_selector_memory
from .starsearch_scrape import FileDownloadError, StarSearchEmptyPageError, is_noise_class
from .utils import scrape_failure
from .web_address import own_words, shown, web_parts, without_credentials

logger = logging.getLogger(__name__)


class UnsupportedStarSearchOptionError(ValueError):
    """A request asked production StarSearch mode for an unimplemented control."""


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
    LIGHT = "light"  # Always use lightweight (httpx + markdownify)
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
_HOW_TO_SKIP = 'StarSearch always checks certificates. render_mode "light" can read the page without the check, with Playwright'
_NO_WAY_TO_SKIP = "skip_tls_verification has no effect on this server, because StarSearch always checks certificates"

DEFAULT_MAX_RETRIES = 2  # Total attempts = max_retries + 1
RETRY_BACKOFFS = [1, 2, 4, 8, 16, 32]  # Seconds: exponential up to 32s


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


def _host_answered(error: Exception) -> bool:
    """True when the host is fine and only this page or request was unusable.

    Such an error doesn't count against the host's circuit breaker.
    """
    if isinstance(error, StarSearchEmptyPageError):
        return not _unhealthy_status(error.status or 200)
    if isinstance(error, DocumentFetchError):
        return error.status is not None and not _unhealthy_status(error.status)
    # A host that offers a file to save has answered.
    return isinstance(error, (DocumentError, FileDownloadError))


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
    working pages on the same site (Scriptorium blackreach#3). Exceptions are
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

    Uses a persistent httpx client for connection pooling on lightweight
    fetches. Call ``await scraper.close()`` when done to release resources.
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
        # Persistent HTTP client for connection pooling
        self._http_client: Optional[httpx.AsyncClient] = None
        # ChangeTracker for /v1/scrape changeTracking=True. Lazily initialized
        # on first use; tests can override `self._change_tracker` directly.
        self._change_tracker = None  # type: ignore[assignment]
        # SelectorMemory for recording/returning successful CSS selectors.
        # Lazily initialized on first use; tests can override directly.
        self._selector_memory: Optional[SelectorMemory] = None

    def _get_http_client(self) -> httpx.AsyncClient:
        """Lazy-init shared httpx client with keep-alive / connection pooling."""
        if self._http_client is None:
            limits = httpx.Limits(
                max_keepalive_connections=20,
                max_connections=50,
                keepalive_expiry=30.0,
            )
            self._http_client = httpx.AsyncClient(
                limits=limits,
                follow_redirects=True,
                timeout=httpx.Timeout(30.0, connect=5.0),
            )
        return self._http_client

    async def close(self) -> None:
        """Close persistent HTTP client. Safe to call multiple times."""
        if self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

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
    ) -> ScrapeData:
        """Scrape a single page with automatic retry on transient errors.

        Retries up to max_retries times with exponential backoff on timeout,
        connection, and server errors. Client errors (4xx) are not retried.

        Per-domain rate limiting waits politely before requesting.
        The circuit breaker (if configured) prevents hammering domains that are
        returning persistent errors, protecting both the target and our resources.

        ``skip_tls_verification`` lets Playwright read a site whose certificate
        is not valid. StarSearch and the plain HTTP request always check it.
        """
        from .security import refuse_credentials, validate_public_url

        refuse_credentials(url)
        await validate_public_url(
            url,
            allow_private=getattr(self.browser, "allow_private_network", False) is True,
            resolve_dns=isinstance(self.browser, BrowserManager),
        )

        if formats is None:
            formats = [OutputFormat.MARKDOWN]

        domain = extract_domain(url)
        cb = self._cb or get_circuit_breaker()
        rl = self._rl or get_domain_rate_limiter()

        # 1. Rate limit: acquire token (waits if bucket empty)
        wait_time = await rl.acquire_or_wait(domain)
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

        # 3. Wrap the actual scrape in the circuit breaker. A host that redirected
        # did answer, so a refusal after that belongs to the host it led to.
        try:
            result = await cb.call(
                domain,
                self._scrape_impl,
                url, formats, headers,
                wait_for, actions, include_tags, exclude_tags,
                only_main_content, timeout, proxy, max_retries, scroll,
                render_mode, skip_tls_verification, summary, mobile,
                block_ads, remove_base64_images, change_tracking,
                cookies, location,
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
        except Exception as exc:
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
    ) -> ScrapeData:
        """Internal implementation — wrapped by circuit breaker."""

        try:
            mode = RenderMode(render_mode)
        except ValueError as exc:
            allowed = ", ".join(item.value for item in RenderMode)
            raise UnsupportedRenderModeError(
                f"Unsupported render_mode; expected one of: {allowed}"
            ) from exc

        # StarSearch is the primary renderer whenever it is configured.  The
        # old flow performed a plain httpx fetch first, so most "StarSearch"
        # scrapes never touched the anti-detect browser at all.
        #
        # Explicit light mode is the caller-controlled HTTP opt-out. Production
        # StarSearch mode otherwise fails closed: daemon failures and unsupported
        # controls never become a less protected Playwright request implicitly.
        unsupported_options = [
            name
            for name, enabled in (
                ("headers", bool(headers)),
                ("mobile", mobile),
                ("block_ads", block_ads),
            )
            if enabled
        ]
        starsearch_unsupported = bool(unsupported_options)
        starsearch_backend = getattr(self.browser, "backend", "playwright") == "starsearch"
        allow_playwright_fallback = bool(
            getattr(self.browser, "allow_playwright_fallback", True)
        )
        explicit_starsearch = mode == RenderMode.STARSEARCH
        starsearch_enforced = explicit_starsearch or (
            starsearch_backend and not allow_playwright_fallback
        )
        if mode != RenderMode.LIGHT and starsearch_unsupported and starsearch_enforced:
            raise UnsupportedStarSearchOptionError(
                "StarSearch does not yet support: " + ", ".join(unsupported_options)
            )
        # Chromium opens a PDF in a viewer with no HTML. Cookies and a proxy belong
        # to the browser route, so a request with either is never sent around it.
        can_fetch_directly = not (proxy or cookies or headers)
        tried_directly = can_fetch_directly and looks_like_pdf_url(url)
        picks_elements = bool(actions or include_tags)
        failed_download: Optional[DocumentFetchError] = None
        if tried_directly:
            try:
                pdf = await self._scrape_pdf(url, formats, timeout, picks_elements=picks_elements)
            except DocumentFetchError as exc:
                if exc.status and _unhealthy_status(exc.status):
                    raise  # The host wants to be left alone.
                # The browser may still reach it.
                logger.info(f"No direct download from {extract_domain(url)}: {type(exc).__name__}")
                pdf, failed_download = None, exc
            if pdf:
                return await self._postprocess_result(
                    url, pdf, remove_base64_images, change_tracking, backend="document"
                )
        empty_status: Optional[int] = None
        ss: Optional[ScrapeData] = None
        if mode != RenderMode.LIGHT and not starsearch_unsupported:
            try:
                from . import starsearch_scrape
                if not starsearch_scrape.tcp_addr():
                    raise HuginnRuntimeError("StarSearch TCP is not configured")
                languages = (location or {}).get("languages") or []
                locale = str(languages[0]) if languages else "en-US"
                ss = await starsearch_scrape.scrape(
                    url,
                    formats=formats,
                    only_main_content=only_main_content,
                    timeout=max(1.0, timeout / 1000),
                    retries=max_retries + 1,
                    actions=actions,
                    wait_for=wait_for,
                    scroll=scroll,
                    include_tags=include_tags,
                    exclude_tags=exclude_tags,
                    cookies=cookies,
                    proxy=proxy,
                    locale=locale,
                    allow_private_network=(
                        getattr(self.browser, "allow_private_network", False) is True
                    ),
                )
                if ss and any((
                    ss.markdown,
                    ss.html,
                    ss.raw_html,
                    ss.links,
                    ss.screenshot,
                    (ss.metadata or {}).get("blocked_by"),
                )):
                    # The API knows the whole text, not what a click or a selector
                    # would leave of it, and its wording is no change of the page.
                    needs_the_page = actions or include_tags or exclude_tags or change_tracking
                    if (ss.metadata or {}).get("blocked_by") and can_fetch_directly and not needs_the_page:
                        page = await self._read_officially(url, formats, ss)
                        if page:
                            return await self._postprocess_result(
                                url, page, remove_base64_images, change_tracking, backend="official_api"
                            )
                    logger.info(f"Scraped {shown(url)} via StarSearch (anti-detect)")
                    return await self._postprocess_result(
                        url, ss, remove_base64_images, change_tracking, backend="starsearch"
                    )
                raise HuginnRuntimeError("StarSearch returned no usable content")
            except StarSearchEmptyPageError as empty:
                # Many PDF addresses do not end in .pdf (arxiv.org/pdf/1706.03762).
                # An empty error page is no sign of one, and asking again would not help.
                pdf = None
                may_be_document = can_fetch_directly and (empty.status or 200) < 400
                if may_be_document and not (tried_directly and empty.final_url == url):
                    try:
                        pdf = await self._scrape_pdf(
                            empty.final_url, formats, timeout, source_url=url, picks_elements=picks_elements
                        )
                        failed_download = None
                    except DocumentFetchError as exc:
                        failed_download = exc
                if pdf:
                    return await self._postprocess_result(
                        url, pdf, remove_base64_images, change_tracking, backend="document"
                    )
                wants_rest = bool(failed_download and _unhealthy_status(failed_download.status or 200))
                if failed_download and may_be_document and (starsearch_enforced or wants_rest):
                    raise DocumentFetchError(
                        f"{own_words(empty)}. {own_words(failed_download)}", failed_download.status, failed_download.url or empty.final_url
                    ) from failed_download
                if starsearch_enforced or _unhealthy_status(empty.status or 200):
                    raise
                empty_status = empty.status if (empty.status or 0) >= 400 else None
                logger.warning(f"{text_of(empty)}, falling back to Playwright")
            except FileDownloadError as download:
                # Playwright would be offered the same file, so no other browser
                # is tried. A direct download that failed before is named too.
                logger.info(f"{shown(url)} is a file download: no page to read, no other browser asked")
                if failed_download is None:
                    raise
                raise FileDownloadError(url, failed_download) from download
            except Exception as e:
                # After a refusal no other browser asks the same host. Playwright would skip the certificate check.
                if isinstance(e, CertificateInvalidError) and skip_tls_verification:
                    e.advice = _NO_WAY_TO_SKIP if starsearch_backend and not allow_playwright_fallback else _HOW_TO_SKIP
                refused = isinstance(e, CertificateInvalidError) or ss is not None and (ss.metadata or {}).get("status_code") == 429
                if starsearch_enforced or refused:
                    raise
                if text_of(e) == "StarSearch TCP is not configured":
                    logger.warning("StarSearch is not configured (set HUGINN_STARSEARCH_TCP); using Playwright")
                else:
                    logger.warning(f"StarSearch scrape failed for {shown(url)}: {own_words(e)}, falling back to Playwright")

        if mode != RenderMode.LIGHT and starsearch_enforced:
            raise HuginnRuntimeError("StarSearch production path could not serve the request")

        # ── Lightweight rendering path ────────────────────────────────────
        # If render_mode is "light" or "auto", try lightweight HTTP fetch first.
        # Fall back to full browser if content is too thin or if mode is "auto"
        # and detection suggests JS is needed.
        requires_browser = bool(actions or cookies or mobile or block_ads or wait_for or scroll)
        if mode != RenderMode.FULL and not requires_browser:
            try:
                # Quick HEAD request to detect JS requirements
                client = self._get_http_client()
                head_resp = await client.head(
                    url,
                    headers={"User-Agent": ua()},
                )
                head_headers = dict(head_resp.headers)

                detected = detect_render_mode(url, head_headers, force=mode)

                if detected == RenderMode.LIGHT:
                    result = await self.lightweight_scrape(
                        url=url,
                        formats=formats,
                        only_main_content=only_main_content,
                        timeout=timeout,
                        headers=headers,
                    )
                    # Check if content is thin — might need JS after all
                    if result.markdown and len(result.markdown) > 200:
                        return await self._postprocess_result(
                            url, result, remove_base64_images, change_tracking, backend="light"
                        )
                    elif not result.markdown:
                        # Empty result — fall through to full browser
                        logger.info(f"Lightweight scrape returned empty for {shown(url)}, falling back to full browser")
                    else:
                        logger.info(f"Lightweight scrape returned thin content ({len(result.markdown)} chars), falling back to full browser")
            except Exception as e:
                if starsearch_enforced and (refused := certificate_refusal(e)):  # Playwright may not step in.
                    refused.advice = _NO_WAY_TO_SKIP if skip_tls_verification else ""
                    raise refused from e
                logger.warning(f"Lightweight scrape failed for {shown(url)}: {own_words(e)}, falling back to full browser")
        # Fall through to full browser rendering for unsupported StarSearch
        # options, explicit full mode without StarSearch, or failed light mode.

        last_error = None
        pdf_text: Optional[str] = None  # extracted if page is PDF
        # Firecrawl parity: mobile device emulation. When mobile=True,
        # pass the iPhone 13 device descriptor to Playwright's
        # new_context() so the browser uses mobile viewport / UA / touch.
        device = _MOBILE_DEVICE if mobile else None
        for attempt in range(max_retries + 1):
            context, answered = None, 0
            try:
                context_kwargs: Dict[str, Any] = {"proxy": proxy, "device": device, "ignore_https_errors": skip_tls_verification}
                languages = (location or {}).get("languages") or []
                if languages:
                    context_kwargs["locale"] = str(languages[0])
                context = await self.browser.new_context(**context_kwargs)
                page = await self.browser.new_page(context)

                if cookies:
                    parsed_url = urlparse(url)
                    cookie_url = f"{parsed_url.scheme}://{parsed_url.netloc}"
                    await context.add_cookies([
                        {"name": name, "value": value, "url": cookie_url}
                        for name, value in cookies.items()
                    ])

                # Firecrawl parity: block ad network requests at the network
                # layer. Each ad domain gets a route handler that aborts the
                # request before it reaches the page — saves bandwidth + speeds
                # up the scrape. We register synchronously here so the routes
                # are active before any subresource loads.
                if block_ads:
                    async def _abort_route(route):
                        await route.abort()
                    for pattern in _AD_DOMAINS:
                        # MagicMock-based tests don't await page.route(); in real
                        # Playwright the call returns a coroutine, so we await it.
                        route_call = page.route(pattern, _abort_route)
                        if asyncio.iscoroutine(route_call):
                            await route_call

                # Set extra headers if provided
                if headers:
                    await context.set_extra_http_headers(headers)

                # Navigate to URL
                # set_default_timeout is sync in Playwright; suppress mock coroutine warning
                result = page.set_default_timeout(timeout)
                if asyncio.iscoroutine(result):
                    await result
                success = await self.browser.navigate(page, url)
                # Read now: another request may put its own status there during the next wait.
                answered = self.browser.last_status_code
                if not success:
                    # Keep a real HTTP error status (404, 403, ...) when the server answered;
                    # 500 "Navigation failed" only means no response at all.
                    status = answered
                    if isinstance(status, int) and status >= 400:
                        landed = getattr(self.browser, "last_url", None)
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
                    reason = f"Navigation failed. {failed_download}" if failed_download else "Navigation failed"
                    status = (failed_download and failed_download.status) or empty_status or 500
                    return ScrapeData(metadata={"url": url, "status_code": status, "error": reason, "backend": "playwright"})

                # Check if response is a PDF -- use PDF extractor instead
                try:
                    content_type = ""
                    try:
                        resp_obj = await page.evaluate("() => document.contentType || ''")
                        content_type = resp_obj or ""
                    except Exception:
                        pass

                    if url.lower().endswith(".pdf") or "application/pdf" in content_type:
                        logger.info(f"PDF detected for {shown(url)}, using PDF extractor")
                        # Download PDF bytes via persistent client
                        pdf_client = self._get_http_client()
                        pdf_resp = await pdf_client.get(url)
                        if pdf_resp.status_code == 200:
                            pdf_text = await extract_pdf_text(pdf_resp.content)
                            return ScrapeData(
                                markdown=pdf_text,
                                metadata={
                                    "url": url,
                                    "title": url.split("/")[-1],
                                    "status_code": pdf_resp.status_code,
                                    "content_type": "pdf",
                                },
                            )
                except Exception as e:
                    logger.warning(f"PDF extraction attempt failed for {shown(url)}: {own_words(e)}")
                    # Fall through to normal HTML extraction

                # Smart wait: selector, networkIdle, domContentLoaded, or timeout
                if wait_for:
                    strategy, value = parse_wait_for(wait_for)
                    await self.browser.smart_wait(page, strategy, value, timeout_ms=timeout)

                # Execute pre-extraction actions
                if actions:
                    await self.browser.execute_actions(page, actions)

                # Auto-scroll for dynamic content
                if scroll:
                    await self.browser.auto_scroll(page)

                # Extract content
                content = await self.browser.extract_content(page)

                # Get actual HTTP status from the navigation response
                status_code = answered or 200
                current_url = content.get("url", url)

                result = ScrapeData(metadata={
                    "url": current_url,
                    "title": content.get("title", ""),
                    "description": content.get("description", ""),
                    "language": content.get("language", "en"),
                    "status_code": status_code,
                })

                # Extract in requested formats
                for fmt in formats:
                    if fmt == OutputFormat.MARKDOWN:
                        result.markdown = await self.browser.to_markdown(page, content)
                    elif fmt == OutputFormat.HTML:
                        result.html = await self.browser.to_html(page, only_main=only_main_content)
                    elif fmt == OutputFormat.RAW_HTML:
                        result.raw_html = await page.content()
                    elif fmt == OutputFormat.SCREENSHOT:
                        result.screenshot = await self.browser.take_screenshot(page)
                    elif fmt == OutputFormat.LINKS:
                        result.links = await self.browser.get_links(page, base_url=url)
                    elif fmt == OutputFormat.METADATA:
                        # Already collected in metadata
                        pass
                    elif fmt == OutputFormat.PDF:
                        result.pdf_text = pdf_text

                # Apply include/exclude tag filtering on HTML
                if include_tags or exclude_tags:
                    result = await self._filter_tags(page, result, include_tags, exclude_tags)

                # Truncate very long content to prevent memory issues
                if result.markdown and len(result.markdown) > 500_000:
                    logger.warning(f"Truncating large markdown content ({len(result.markdown)} chars)")
                    result.markdown = result.markdown[:500_000]

                return await self._postprocess_result(
                    url, result, remove_base64_images, change_tracking, backend="playwright"
                )

            except CertificateInvalidError as refused:
                refused.advice = _TO_SKIP_ASK
                raise

            except asyncio.TimeoutError as e:
                error_type, status = classify_error(e)
                last_error = e
                logger.warning(f"Scrape attempt {attempt + 1}/{max_retries + 1} failed for {shown(url)}: {error_type} ({status})")
                if attempt < max_retries:
                    backoff = RETRY_BACKOFFS[min(attempt, len(RETRY_BACKOFFS) - 1)]
                    # Rotate proxy if pool available
                    if self._proxy_pool:
                        proxy = self._proxy_pool[attempt % len(self._proxy_pool)]
                        logger.info(f"Rotating to proxy {proxy.get('server', 'unknown')} for retry")
                    logger.info(f"Retrying in {backoff}s...")
                    await asyncio.sleep(backoff)
                    continue
                return ScrapeData(metadata={"url": url, "error": "Request timed out", "status_code": 408, "error_type": error_type})

            except Exception as e:
                error_type, status = classify_error(e)
                last_error = e
                logger.warning(f"Scrape attempt {attempt + 1}/{max_retries + 1} failed for {shown(url)}: {error_type} ({status})")
                # Don't retry captcha, paywall, or client errors
                if error_type in ("captcha", "paywall", "client_error"):
                    resolved_status = answered or status
                    return ScrapeData(
                        metadata={
                            "url": url,
                            "error": own_words(e, url),
                            "status_code": resolved_status,
                            "error_type": error_type,
                        }
                    )
                if error_type == "rate_limited":
                    resolved_status = answered or status
                    # Rate limited: still retry, but with longer backoff and proxy rotation
                    if attempt < max_retries:
                        backoff = RETRY_BACKOFFS[min(attempt + 1, len(RETRY_BACKOFFS) - 1)]
                        if self._proxy_pool:
                            proxy = self._proxy_pool[attempt % len(self._proxy_pool)]
                            logger.info(f"Rate-limited; rotating to proxy {proxy.get('server', 'unknown')} and waiting {backoff}s")
                        logger.info(f"Rate-limited; retrying in {backoff}s...")
                        await asyncio.sleep(backoff)
                        continue
                    return ScrapeData(
                        metadata={
                            "url": url,
                            "error": own_words(e, url),
                            "status_code": resolved_status,
                            "error_type": error_type,
                        }
                    )
                if attempt < max_retries:
                    backoff = RETRY_BACKOFFS[min(attempt, len(RETRY_BACKOFFS) - 1)]
                    if self._proxy_pool:
                        proxy = self._proxy_pool[attempt % len(self._proxy_pool)]
                        logger.info(f"Rotating to proxy {proxy.get('server', 'unknown')} for retry")
                    logger.info(f"Retrying in {backoff}s...")
                    await asyncio.sleep(backoff)
                    continue
                # All retries exhausted
                resolved_status = answered or status
                return ScrapeData(
                    metadata={
                        "url": url,
                        "error": own_words(e, url),
                        "status_code": resolved_status,
                        "error_type": error_type,
                    }
                )

            finally:
                if context:
                    try:
                        await context.close()
                    except Exception:
                        pass

        # Should never reach here, but guard
        return ScrapeData(metadata={"url": url, "error": own_words(last_error, url) if last_error else "Nothing was tried", "status_code": 500})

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
            allow_private=getattr(self.browser, "allow_private_network", False) is True,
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
    ) -> ScrapeData:
        """Lightweight page extraction using httpx + markdownify.

        Skips full browser rendering. Much faster for static pages.
        Falls back gracefully if content is thin.
        """
        if formats is None:
            formats = [OutputFormat.MARKDOWN]

        request_headers = {
            "User-Agent": ua(),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        if headers:
            request_headers.update(headers)

        client = self._get_http_client()
        resp = await client.get(url, headers=request_headers)
        resp.raise_for_status()
        html_content = resp.text

        # Parse with BeautifulSoup
        soup = BeautifulSoup(html_content, "html.parser")

        # Extract metadata
        title = soup.title.string.strip() if soup.title and soup.title.string else ""
        description_tag = soup.find("meta", attrs={"name": "description"})
        description = description_tag.get("content", "") if description_tag else ""
        lang_tag = soup.find("html")
        language = lang_tag.get("lang", "en") if lang_tag else "en"

        result = ScrapeData(metadata={
            "url": str(resp.url),
            "title": title,
            "description": description,
            "language": language,
            "status_code": resp.status_code,
            "render_mode": "light",
        })

        # Extract main content
        main = soup.find("main") or soup.find("article") or soup.find(attrs={"role": "main"})
        if main and only_main_content:
            content_el = main
        else:
            content_el = soup.body or soup

        # Remove noise elements
        for tag in content_el.find_all(["script", "style", "nav", "footer", "header", "aside"]):
            tag.decompose()
        for tag in content_el.find_all(class_=is_noise_class):
            tag.decompose()

        # Format outputs
        for fmt in formats:
            if fmt == OutputFormat.MARKDOWN:
                html_str = str(content_el)
                md = markdownify.markdownify(html_str, heading_style="ATX", bullets="-")
                # Clean up excessive blank lines
                import re
                md = re.sub(r"\n{3,}", "\n\n", md).strip()
                if len(md) > 500_000:
                    logger.warning(f"Truncating large markdown content ({len(md)} chars)")
                    md = md[:500_000]
                result.markdown = md
            elif fmt == OutputFormat.HTML:
                result.html = str(content_el)
            elif fmt == OutputFormat.RAW_HTML:
                result.raw_html = html_content
            elif fmt == OutputFormat.LINKS:
                result.links = [a.get("href") for a in content_el.find_all("a", href=True)]

        return result
