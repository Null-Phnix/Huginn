"""Scrape endpoint — single-page scraping in multiple formats."""

import asyncio
import logging
import time
from collections.abc import Coroutine
from typing import Any, Optional, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Request

from ..config import HuginnConfig
from ..errors import HuginnRuntimeError, text_of
from ..link_text import link_text
from ..models import ErrorCode, OutputFormat, ScrapeData, ScrapeRequest, ScrapeResponse
from ..proxy import ProxyUnavailable
from ..reading import page_version, read_part, read_relevant
from ..scraper import Scraper, TurnTimeoutError
from ..state import get_state, limiter
from ..utils import (
    EGRESS_CACHE_CONTRACT,
    _map_exception_to_error_code,
    attach_egress_metadata,
    failure_code,
    get_proxy_provider,
    proxy_failure_likely,
    scrape_failure,
)
from ..web_address import own_words

logger = logging.getLogger(__name__)

DEFAULT_QUERY_CHARS = 8_000
_LOOK_FOR_CALLER_S = 0.5
T = TypeVar("T")


def _cache_context(req: ScrapeRequest, egress_identity: Optional[dict] = None) -> dict:
    """Canonical request options that materially affect scraped output."""
    payload = req.model_dump(mode="json", by_alias=True, exclude_none=True)
    payload.pop("url", None)
    payload.pop("formats", None)
    # Parts are cut from the cached page, so every part shares one entry.
    for field in ("max_chars", "start_char", "page_version", "query", "link_text_only"):
        payload.pop(field, None)
    payload["_egress"] = egress_identity or {"mode": "direct"}
    payload["_egress_contract"] = EGRESS_CACHE_CONTRACT
    return payload


class CallerLeftError(HuginnRuntimeError):
    """Nobody waits for the answer any more."""

    def __init__(self) -> None:
        super().__init__("The caller left before the page was read")


async def _while_caller_waits(request: Request, reading: Coroutine[Any, Any, T]) -> T:
    """What *reading* gives. It stops when the caller hangs up, so no site is asked for nobody."""
    task = asyncio.ensure_future(reading)
    try:
        while True:
            if await request.is_disconnected():
                raise CallerLeftError()
            if (await asyncio.wait({task}, timeout=_LOOK_FOR_CALLER_S))[0]:
                return task.result()
    finally:
        task.cancel()


class PageChangedError(ValueError):
    """The page is not the one the caller's offsets belong to."""


def _read_as_asked(req: ScrapeRequest, data: ScrapeData) -> ScrapeData:
    """Cut the markdown to the part or the passages the caller asked for."""
    if not req.reads_a_part:
        return data
    markdown = data.markdown or ""
    linkless = link_text(markdown) if req.link_text_only else None
    page = linkless.text if linkless else markdown
    version = page_version(page)
    if req.page_version is not None and req.page_version != version:
        raise PageChangedError(
            "The page changed after the part before this one, so start_char points somewhere else. "
            "Read it again from the start."
        )
    if req.query:
        title = (data.metadata or {}).get("title")
        text, info = read_relevant(
            markdown,
            req.query,
            req.max_chars or DEFAULT_QUERY_CHARS,
            title if isinstance(title, str) else "",
            linkless,
        )
    else:
        text, info = read_part(page, req.start_char, req.max_chars or len(page))
    info["page_version"] = version
    return data.model_copy(
        update={"markdown": text, "metadata": {**(data.metadata or {}), "reading": info}}
    )


async def _page_response(
    req: ScrapeRequest, data: ScrapeData, warnings: Optional[list[str]] = None, **fields: Any
) -> ScrapeResponse:
    """Answer with a page that was read, cut as asked."""
    warnings = [*(warnings or []), *((data.metadata or {}).get("notes") or [])]
    missing = (data.metadata or {}).get("unsupported_formats")
    if missing:
        source = (
            "The text came from the site's own API"
            if data.metadata.get("official_source")
            else "This address is a PDF"
        )
        warnings.append(f"{source}, so these formats are missing: {', '.join(missing)}.")
    if req.start_char and req.page_version is None:
        warnings.append(
            "start_char was sent without page_version, so a change of the page since the last part "
            "would not be noticed."
        )
    try:
        # A long page takes a moment to search, so other requests get the loop meanwhile.
        part = await asyncio.to_thread(_read_as_asked, req, data)
    except PageChangedError as exc:
        return ScrapeResponse(success=False, error=own_words(exc, req.url), error_code=ErrorCode.PAGE_CHANGED)
    return ScrapeResponse(success=True, data=part, warnings=warnings, **fields)


def _is_cacheable(req: ScrapeRequest) -> bool:
    """Sensitive, stateful, or derived requests must execute every time."""
    return not any((
        req.actions,
        req.headers,
        req.cookies,
        req.summary,
        req.change_tracking,
        req.extract,
    ))


async def _do_scrape(request: Request, req: ScrapeRequest, config: HuginnConfig) -> ScrapeResponse:
    """Core scrape logic — shared by /v1/probe and /v1/scrape alias."""
    state = get_state()
    if not state.browser:
        raise HTTPException(status_code=503, detail="Browser not initialized")

    from ..cache import cache_scrape_result, get_cached_scrape_result
    from ..circuit_breaker import CircuitOpenError as CBCircuitOpen
    from ..circuit_breaker import extract_domain, get_circuit_breaker

    cb = get_circuit_breaker()
    domain = extract_domain(req.url)

    # Check circuit breaker first
    if cb.is_open(domain):
        if state.replay_log:
            await state.replay_log.log_scrape(
                url=req.url, method="scrape", status="blocked",
                error="circuit_open", request=req.model_dump(exclude_none=True),
            )
        return ScrapeResponse(
            success=False,
            error=(
                f"Circuit breaker open for {domain}. Domain is temporarily blocked due to repeated failures. "
                f"Next probe allowed in {cb.retry_after(domain):.0f}s; "
                "POST /v1/circuit-breakers/reset clears it now."
            ),
            error_code=ErrorCode.CIRCUIT_OPEN,
        )

    proxy_provider = get_proxy_provider(config)

    # Check response cache. Egress identity is part of the key so a direct
    # response is never silently reused after a proxy policy is enabled.
    formats = req.formats or [OutputFormat.MARKDOWN]
    cacheable = _is_cacheable(req)
    cache_context = _cache_context(req, proxy_provider.cache_identity())
    cached = await get_cached_scrape_result(req.url, formats, extra=cache_context) if cacheable else None
    if cached:
        response = await _page_response(req, cached, cached=True)
        if state.replay_log:
            await state.replay_log.log_scrape(
                url=req.url, method="scrape", status="cache_hit" if response.success else "error",
                error=None if response.success else f"from the cache: {response.error}",
                request=req.model_dump(exclude_none=True),
            )
        return response

    scraper = Scraper(state.browser, cb)
    proxy_lease = None

    _t0 = time.perf_counter()
    _replay_status = "success"
    _replay_error: Optional[str] = None
    try:
        proxy_lease = proxy_provider.acquire(session_key=domain)
        proxy_dict = proxy_lease.as_browser_proxy()
        data = await _while_caller_waits(request, scraper.scrape(
            url=req.url,
            formats=formats,
            headers=req.headers,
            wait_for=req.wait_for,
            actions=[a.model_dump(mode="json") for a in req.actions] if req.actions else None,
            include_tags=req.include_tags,
            exclude_tags=req.exclude_tags,
            only_main_content=req.only_main_content,
            timeout=req.timeout,
            proxy=proxy_dict,
            max_retries=req.max_retries,
            scroll=req.scroll,
            render_mode=req.render_mode,
            skip_tls_verification=req.skip_tls_verification,
            mobile=req.mobile,
            block_ads=req.block_ads,
            remove_base64_images=req.remove_base64_images,
            change_tracking=req.change_tracking,
            cookies=req.cookies,
            location=req.location.model_dump(exclude_none=True) if req.location else None,
            timeout_covers_turn=True,
        ))
        failure = scrape_failure(data)
        if failure:
            status, message = failure
            if proxy_lease and proxy_failure_likely(status, message):
                proxy_lease.report_failure(message)
            _replay_status = "error"
            _replay_error = message
            if req.reads_a_part and data and data.markdown:
                # An error page can be long as well. Its version is no concern here.
                data = await asyncio.to_thread(_read_as_asked, req.model_copy(update={"page_version": None}), data)
            return ScrapeResponse(
                success=False,
                data=data,
                error=message,
                error_code=failure_code(data, status),
            )

        if proxy_lease:
            proxy_lease.report_success()
        attach_egress_metadata(data, proxy_provider, proxy_lease)
        if cacheable and (data.markdown or data.html or data.raw_html or data.links or data.screenshot):
            await cache_scrape_result(
                req.url,
                formats,
                data,
                extra=cache_context,
            )
        summary = None
        if req.summary:
            from ..llm import _summarize_text
            text = (data.markdown or "").strip() or (data.html or "").strip()
            summary = await _summarize_text(text)
        warnings = []
        if req.extract:
            warnings.append("Inline extract is not executed by /v1/scrape yet; use /v1/extract.")
        if req.proxy is not None:
            warnings.append(
                "The Firecrawl proxy mode does not create managed egress; Huginn used the "
                f"server proxy provider mode={proxy_provider.mode}."
            )
        response = await _page_response(req, data, warnings, summary=summary)
        if not response.success:
            _replay_status, _replay_error = "error", response.error
        return response
    except CBCircuitOpen:
        _replay_status = "blocked"
        _replay_error = "circuit_open"
        return ScrapeResponse(
            success=False,
            error=f"Circuit breaker opened for {domain} during request.",
            error_code=ErrorCode.CIRCUIT_OPEN,
        )
    except asyncio.TimeoutError:
        if proxy_lease:
            proxy_lease.report_failure(f"timed out after {req.timeout}ms")
        _replay_status = "timeout"
        _replay_error = f"timed out after {req.timeout}ms"
        return ScrapeResponse(
            success=False,
            error=f"Request timed out after {req.timeout}ms",
            error_code=ErrorCode.TIMEOUT,
        )
    except ProxyUnavailable as e:
        _replay_status = "blocked"
        _replay_error = own_words(e, req.url)
        return ScrapeResponse(
            success=False,
            error=own_words(e, req.url),
            error_code=ErrorCode.SERVICE_UNAVAILABLE,
        )
    except Exception as e:
        if proxy_lease and proxy_failure_likely(message=text_of(e)):
            proxy_lease.report_failure(own_words(e))
        error_code = _map_exception_to_error_code(e)
        _replay_status = "error"
        _replay_error = own_words(e, req.url)
        response = ScrapeResponse(success=False, error=own_words(e, req.url), error_code=error_code)
        response._site_was_asked = not isinstance(e, TurnTimeoutError)
        return response
    finally:
        if state.replay_log:
            duration_ms = int((time.perf_counter() - _t0) * 1000)
            try:
                await state.replay_log.log_scrape(
                    url=req.url,
                    method="scrape",
                    status=_replay_status,
                    error=_replay_error,
                    duration_ms=duration_ms,
                    request=req.model_dump(exclude_none=True),
                )
            except Exception:
                logger.debug("Replay log write failed", exc_info=True)


def create_scrape_router(config: HuginnConfig, verify_api_key) -> APIRouter:
    router = APIRouter()

    @router.post("/v1/probe", response_model=ScrapeResponse, tags=["Scrape"])
    @limiter.limit("100/minute")
    async def scrape(request: Request, req: ScrapeRequest, auth=Depends(verify_api_key)):
        """Scrape a single URL and return content in requested formats."""
        return await _do_scrape(request, req, config)

    return router
