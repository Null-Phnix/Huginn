"""
Huginn background task runners and SSE streaming generators.

Moved from api.py during the v1.5 router split.  All functions access
shared state through get_state() instead of module-level globals.
"""

import asyncio
import inspect
import json
import logging
from typing import Awaitable, Callable, List, Optional

from pydantic import BaseModel

from .crawler import Crawler, CrawlResult
from .errors import HuginnValueError, text_of
from .extractor import Extractor
from .models import (
    CrawlRequest,
    DistillRequest,
    FlockRequest,
    FlockResultItem,
    OutputFormat,
)
from .proxy import ProxyUnavailable
from .scraper import Scraper
from .state import get_state
from .utils import (
    EGRESS_CACHE_CONTRACT,
    _map_exception_to_error_code,
    attach_egress_metadata,
    failure_code,
    get_proxy_provider,
    proxy_failure_likely,
    scrape_failure,
    scrape_options_kwargs,
    sse_event,
)
from .web_address import own_words
from .webhook import fire_webhook_for_job

logger = logging.getLogger(__name__)

_CANCELLED = "Job cancelled"


async def _close_scraper(scraper) -> None:
    """Close real scraper resources while remaining friendly to simple test doubles."""
    close = getattr(scraper, "close", None)
    if not close:
        return
    result = close()
    if inspect.isawaitable(result):
        await result


def _crawl_scrape_kwargs(req: CrawlRequest) -> dict:
    """Translate every CrawlRequest.scrapeOptions field into Scraper kwargs."""
    kwargs = scrape_options_kwargs(req.scrape_options)
    kwargs.pop("only_main_content", None)
    kwargs.pop("timeout", None)
    return kwargs


# ─── Starting and Ending Jobs ───────────────────────────────────────────────

async def _start_job(job_type: str, run: Callable, req: BaseModel) -> str:
    """Store a job, start it in the background and return its ID."""
    state = get_state()
    job_id = await state.job_store.create_job(
        job_type, req.model_dump(mode="json", exclude_none=True), ttl=state.config.server.job_ttl
    )
    state.crawl_tasks[job_id] = asyncio.create_task(run(job_id, req))
    return job_id


async def start_crawl(req: CrawlRequest) -> str:
    return await _start_job("sweep", run_crawl, req)


async def start_distill(req: DistillRequest) -> str:
    return await _start_job("extract", run_distill, req)


async def start_flock(req: FlockRequest) -> str:
    return await _start_job("flock", run_flock, req)


async def cancel_job(job_id: str) -> Optional[str]:
    """Stop a job that still runs. Returns the state it is in now, or None when there is no such job.

    A job that is over keeps its state and its result.
    """
    state = get_state()
    task = state.crawl_tasks.pop(job_id, None)
    if task:
        task.cancel()
    await state.job_store.update_job(job_id, status="cancelled", error=_CANCELLED)
    job = await state.job_store.get_job(job_id)
    return job["status"] if job else None


async def _run_job(job_id: str, webhook_url: Optional[str], work: Callable[[], Awaitable[dict]]) -> None:
    """Do the work of a job, store how it ended and tell the webhook.

    *work* returns what to store, as arguments of JobStore.update_job().
    """
    state = get_state()
    job_store = state.job_store
    try:
        await job_store.update_job(job_id, status="running")
        await job_store.update_job(job_id, **await work())
    except asyncio.CancelledError:
        await job_store.update_job(job_id, status="cancelled", error=_CANCELLED)
    except Exception as e:
        logger.error(f"Job {job_id} failed: {text_of(e)}", exc_info=True)
        await job_store.update_job(job_id, status="failed", error=own_words(e))
    finally:
        # From here on nobody can cancel it, so the webhook is always told.
        state.crawl_tasks.pop(job_id, None)
    if webhook_url:
        await _tell_webhook(webhook_url, job_id)


async def _tell_webhook(webhook_url: str, job_id: str) -> None:
    """Send the end of a job as it is stored, so that the webhook and the status route agree."""
    job = await get_state().job_store.get_job(job_id)
    if job is None:
        return  # Deleted while it ran.
    await fire_webhook_for_job(
        webhook_url,
        job_id,
        job["type"],
        job["status"],
        success=job["status"] == "completed",
        data=None if job["total"] is None else {"completed": job["completed"], "total": job["total"]},
        error=job["error"],
    )


# ─── Scheduled Jobs ─────────────────────────────────────────────────────────

# What a schedule can start, by the name it uses for it.
_SCHEDULED = {
    "sweep": (CrawlRequest, start_crawl),
    "crawl": (CrawlRequest, start_crawl),
    "distill": (DistillRequest, start_distill),
    "flock": (FlockRequest, start_flock),
}


def check_scheduled_request(job_type: str, request: dict) -> None:
    """Refuse a job that could not run, or a field that would be ignored without a word.

    Raises HuginnValueError for the job type, and pydantic's ValidationError for the request.
    """
    if job_type not in _SCHEDULED:
        raise HuginnValueError(f"job_type must be one of: {', '.join(_SCHEDULED)}")
    model, _ = _SCHEDULED[job_type]
    model.model_validate(request, extra="forbid")


async def schedule_handler(job_type: str, request: dict) -> str:
    """Start the job of a schedule that is due, and return its ID."""
    model, start = _SCHEDULED[job_type]
    return await start(model(**request))


def register_scheduler_handlers():
    """Register handlers with the scheduler's registry."""
    from .scheduler import _HANDLERS
    for job_type in _SCHEDULED:
        _HANDLERS[job_type] = schedule_handler


# ─── Background Task Runners ────────────────────────────────────────────────

def _crawl_end(result: CrawlResult) -> dict:
    """How a crawl ended. One that read no page at all has failed, and the first error says why."""
    if result.errors and not result.completed:
        return {"status": "failed", "error": result.errors[0]}
    return {"status": "completed"}


async def run_crawl(job_id: str, req: CrawlRequest):
    """Background task for crawl jobs."""
    await _run_job(job_id, req.webhook_url, lambda: _crawl(req))


async def _crawl(req: CrawlRequest) -> dict:
    state = get_state()
    _config = state.config
    _browser = state.browser

    scraper_formats = []
    if req.scrape_options:
        scraper_formats = req.scrape_options.formats

    crawler = Crawler(
        browser=_browser,
        max_depth=_config.crawl.max_depth if req.max_depth is None else req.max_depth,
        max_pages=req.limit or _config.crawl.max_pages,
        concurrency=req.max_concurrency or _config.crawl.concurrency,
        delay=_config.crawl.delay_between_requests,
        allow_external=req.allow_external_links,
        allow_backward=req.allow_backward_crawling,
        include_paths=req.include_paths,
        exclude_paths=req.exclude_paths,
        ignore_robots=req.ignore_robots,
        scrape_kwargs=_crawl_scrape_kwargs(req),
    )

    try:
        result = await crawler.crawl(
            start_url=req.url,
            scrape_formats=scraper_formats or [OutputFormat.MARKDOWN],
            only_main_content=req.scrape_options.only_main_content if req.scrape_options else True,
            timeout=req.scrape_options.timeout if req.scrape_options else _config.browser.navigation_timeout,
        )
    finally:
        await _close_scraper(crawler.scraper)

    job_result = {"pages": [page.model_dump(exclude_none=True) for page in result.pages]}
    if result.errors:
        job_result["errors"] = result.errors
    return {
        **_crawl_end(result),
        "job_result": job_result,
        "completed": result.completed,
        "total": result.total_discovered,
    }


async def run_distill(job_id: str, req: DistillRequest):
    """Background task for extract jobs."""
    await _run_job(job_id, req.webhook_url, lambda: _distill(req))


async def _distill(req: DistillRequest) -> dict:
    import httpx
    state = get_state()
    _config = state.config
    _browser = state.browser

    http_client = httpx.AsyncClient(timeout=120, limits=httpx.Limits(max_connections=20))
    try:
        extractor = Extractor(
            browser=_browser,
            llm_provider=_config.extract.llm_provider,
            llm_model=_config.extract.llm_model,
            max_retries=req.max_retries,
            mental_model=req.mental_model,
            http_client=http_client,
        )

        from .templates import get_template
        template = get_template(req.template) if req.template else None

        result = await extractor.extract(
            urls=req.urls,
            prompt=req.prompt,
            schema=req.schema_,
            system_prompt=req.system_prompt,
            output_format=req.format,
            template=template,
            examples=req.examples,
        )

        # A hard failure (nothing scraped, or every LLM call raised) must not
        # be reported as "completed": pollers would see success with no data
        # and no reason. Low-confidence results that did produce data stay
        # completed with success=False and their validation errors.
        if result.get("error") and not result.get("success"):
            return {"status": "failed", "job_result": result, "error": str(result["error"])}
        return {"status": "completed", "job_result": result}
    finally:
        await http_client.aclose()


# ─── Batch Task Runner ─────────────────────────────────────────────────────────

async def run_flock(job_id: str, req: FlockRequest):
    """Background task for batch scrape (flock) jobs."""
    await _run_job(job_id, req.webhook_url, lambda: _flock(req))


async def _flock(req: FlockRequest) -> dict:
    from .cache import cache_scrape_result, get_cached_scrape_result
    from .circuit_breaker import extract_domain, get_circuit_breaker
    from .models import ErrorCode

    state = get_state()
    _config = state.config
    _browser = state.browser

    proxy_provider = get_proxy_provider(_config)
    cb = get_circuit_breaker()
    scraper = Scraper(_browser, cb)
    sem = asyncio.Semaphore(5)
    results: List[FlockResultItem] = []
    cache_context = req.model_dump(mode="json", by_alias=True, exclude_none=True)
    cache_context.pop("urls", None)
    cache_context.pop("formats", None)
    cache_context["_egress"] = proxy_provider.cache_identity()
    cache_context["_egress_contract"] = EGRESS_CACHE_CONTRACT

    async def scrape_one(url: str) -> FlockResultItem:
        from .scraper import _is_valid_http_url
        if not _is_valid_http_url(url):
            return FlockResultItem(
                url=url,
                success=False,
                error=f"Invalid URL (bad scheme or missing host): {url}",
                error_code=ErrorCode.INVALID_URL,
            )
        async with sem:
            domain = extract_domain(url)
            if cb.is_open(domain):
                return FlockResultItem(
                    url=url, success=False,
                    error=f"Circuit breaker open for {domain}",
                    error_code=ErrorCode.CIRCUIT_OPEN,
                )

            cached = await get_cached_scrape_result(
                url,
                req.formats or [OutputFormat.MARKDOWN],
                extra=cache_context,
            )
            if cached:
                return FlockResultItem(url=url, success=True, data=cached, cached=True)

            proxy_lease = None
            try:
                proxy_lease = proxy_provider.acquire(session_key=domain)
                data = await scraper.scrape(
                    url=url,
                    formats=req.formats,
                    include_tags=req.include_tags,
                    exclude_tags=req.exclude_tags,
                    only_main_content=req.only_main_content,
                    timeout=req.timeout,
                    proxy=proxy_lease.as_browser_proxy(),
                )
                failure = scrape_failure(data)
                if failure:
                    status, message = failure
                    if proxy_failure_likely(status, message):
                        proxy_lease.report_failure(message)
                    return FlockResultItem(
                        url=url,
                        success=False,
                        data=data,
                        error=message,
                        error_code=failure_code(data, status),
                    )
                proxy_lease.report_success()
                attach_egress_metadata(data, proxy_provider, proxy_lease)
                if data.markdown or data.html or data.raw_html or data.links or data.screenshot:
                    await cache_scrape_result(
                        url,
                        req.formats or [OutputFormat.MARKDOWN],
                        data,
                        extra=cache_context,
                    )
                return FlockResultItem(url=url, success=True, data=data)
            except asyncio.TimeoutError:
                if proxy_lease:
                    proxy_lease.report_failure(f"timed out after {req.timeout}ms")
                return FlockResultItem(
                    url=url, success=False,
                    error=f"Request timed out after {req.timeout}ms",
                    error_code=ErrorCode.TIMEOUT,
                )
            except ProxyUnavailable as e:
                return FlockResultItem(
                    url=url, success=False, error=own_words(e, url),
                    error_code=ErrorCode.SERVICE_UNAVAILABLE,
                )
            except Exception as e:
                if proxy_lease and proxy_failure_likely(message=text_of(e)):
                    proxy_lease.report_failure(own_words(e))
                return FlockResultItem(
                    url=url, success=False,
                    error=own_words(e, url),
                    error_code=_map_exception_to_error_code(e),
                )

    try:
        tasks = [scrape_one(url) for url in req.urls]
        items = await asyncio.gather(*tasks, return_exceptions=True)

        for i, item in enumerate(items):
            if isinstance(item, FlockResultItem):
                results.append(item)
            elif isinstance(item, Exception):
                results.append(FlockResultItem(
                    url=req.urls[i] if i < len(req.urls) else "unknown",
                    success=False, error=own_words(item),
                    error_code=ErrorCode.NAVIGATION_FAILED,
                ))

        success_count = sum(1 for r in results if r.success)
        partial = success_count > 0 and success_count < len(results)

        return {
            "status": "completed",
            "job_result": {"results": [r.model_dump() for r in results], "partial": partial},
            "completed": success_count,
            "total": len(results),
        }
    finally:
        await _close_scraper(scraper)


# ─── SSE Streaming Generators ────────────────────────────────────────────────

async def stream_crawl(req: CrawlRequest):
    """SSE generator for crawl — yields document events and a final done event."""
    state = get_state()
    _config = state.config
    _browser = state.browser

    scraper_formats = []
    if req.scrape_options:
        scraper_formats = req.scrape_options.formats

    crawler = Crawler(
        browser=_browser,
        max_depth=_config.crawl.max_depth if req.max_depth is None else req.max_depth,
        max_pages=req.limit or _config.crawl.max_pages,
        concurrency=req.max_concurrency or _config.crawl.concurrency,
        delay=_config.crawl.delay_between_requests,
        allow_external=req.allow_external_links,
        allow_backward=req.allow_backward_crawling,
        include_paths=req.include_paths,
        exclude_paths=req.exclude_paths,
        ignore_robots=req.ignore_robots,
        scrape_kwargs=_crawl_scrape_kwargs(req),
    )

    crawl_task = None
    try:
        # Use an asyncio.Queue to relay pages from the crawl task
        page_queue: asyncio.Queue = asyncio.Queue()

        async def _crawl_and_enqueue():
            """Run crawl and put each page into the queue as it completes."""
            try:
                async def _on_page(page):
                    await page_queue.put(("document", page))

                result = await crawler.crawl(
                    start_url=req.url,
                    scrape_formats=scraper_formats or [OutputFormat.MARKDOWN],
                    only_main_content=req.scrape_options.only_main_content if req.scrape_options else True,
                    timeout=req.scrape_options.timeout if req.scrape_options else _config.browser.navigation_timeout,
                    on_page=_on_page,
                )
                await page_queue.put(("done", result))
            except Exception as e:
                logger.error(f"Stream crawl failed: {text_of(e)}", exc_info=True)
                await page_queue.put(("error", own_words(e)))
            finally:
                await _close_scraper(crawler.scraper)

        # Start the crawl task
        crawl_task = asyncio.create_task(_crawl_and_enqueue())

        # Yield events as they arrive
        result_obj = None
        while True:
            try:
                # Use a timeout so we can check if the task completed
                event_type, event_data = await asyncio.wait_for(page_queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                if crawl_task.done():
                    # Check if queue is empty and task is done
                    if page_queue.empty():
                        break
                    continue

            if event_type == "document":
                page_dict = event_data.model_dump(exclude_none=True)
                yield sse_event("document", {"type": "document", "data": page_dict})
            elif event_type == "done":
                result_obj = event_data
                break
            elif event_type == "error":
                yield sse_event("done", {"type": "done", "data": {"success": False, "status": "failed", "error": event_data}})
                return

        # Send final done event
        if result_obj:
            end = _crawl_end(result_obj)
            done_payload = {
                "type": "done",
                "data": {
                    "success": end["status"] == "completed",
                    **end,
                    "completed": result_obj.completed,
                    "total": result_obj.total_discovered,
                    "errors": result_obj.errors,
                },
            }
            yield sse_event("done", done_payload)

    except Exception as e:
        logger.error(f"SSE crawl stream error: {text_of(e)}", exc_info=True)
        yield sse_event("done", {"type": "done", "data": {"success": False, "status": "failed", "error": own_words(e)}})
    finally:
        # Also when the client is gone.
        if crawl_task:
            crawl_task.cancel()


async def jsonl_stream_crawl(req: CrawlRequest):
    """NDJSON (JSON Lines) generator — yields one JSON object per line as pages complete.

    Unlike SSE, NDJSON is simpler to parse: each line is a complete JSON object.
    Clients read line-by-line and parse incrementally without event parsing.
    """
    state = get_state()
    _config = state.config
    _browser = state.browser

    scraper_formats = []
    if req.scrape_options:
        scraper_formats = req.scrape_options.formats

    crawler = Crawler(
        browser=_browser,
        max_depth=_config.crawl.max_depth if req.max_depth is None else req.max_depth,
        max_pages=req.limit or _config.crawl.max_pages,
        concurrency=req.max_concurrency or _config.crawl.concurrency,
        delay=_config.crawl.delay_between_requests,
        allow_external=req.allow_external_links,
        allow_backward=req.allow_backward_crawling,
        include_paths=req.include_paths,
        exclude_paths=req.exclude_paths,
        ignore_robots=req.ignore_robots,
        scrape_kwargs=_crawl_scrape_kwargs(req),
    )

    result_ref: list = [None]
    page_queue: asyncio.Queue = asyncio.Queue()

    async def _crawl_and_stream():
        """Run crawl with real-time page callback."""
        try:
            async def _relay(page_data):
                await page_queue.put(page_data)

            result = await crawler.crawl(
                start_url=req.url,
                scrape_formats=scraper_formats or [OutputFormat.MARKDOWN],
                only_main_content=req.scrape_options.only_main_content if req.scrape_options else True,
                timeout=req.scrape_options.timeout if req.scrape_options else _config.browser.navigation_timeout,
                on_page=_relay,
            )
            result_ref[0] = result
            await page_queue.put(None)  # sentinel
        except Exception as e:
            logger.error(f"JSONL crawl failed: {text_of(e)}", exc_info=True)
            await page_queue.put(None)
        finally:
            await _close_scraper(crawler.scraper)

    crawl_task = asyncio.create_task(_crawl_and_stream())

    try:
        while True:
            try:
                page_data = await asyncio.wait_for(page_queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                if crawl_task.done() and page_queue.empty():
                    break
                continue

            if page_data is None:
                break

            line = json.dumps(page_data.model_dump(exclude_none=True))
            yield line + "\n"

        # Final summary line
        if result_ref[0]:
            end = _crawl_end(result_ref[0])
            summary = {
                "type": "__done__",
                "success": end["status"] == "completed",
                **end,
                "completed": result_ref[0].completed,
                "total": result_ref[0].total_discovered,
                "errors": result_ref[0].errors,
            }
            yield json.dumps(summary) + "\n"
        else:
            yield json.dumps({"type": "__done__", "success": False, "status": "failed"}) + "\n"

    except Exception as e:
        logger.error(f"JSONL crawl stream error: {text_of(e)}", exc_info=True)
        yield json.dumps({"type": "__done__", "success": False, "status": "failed", "error": own_words(e)}) + "\n"
    finally:
        # Also when the client is gone.
        crawl_task.cancel()


async def stream_distill(req: DistillRequest):
    """SSE generator for extract — yields progress events and a final done event."""
    state = get_state()
    _config = state.config
    _browser = state.browser

    extractor = Extractor(
        browser=_browser,
        llm_provider=_config.extract.llm_provider,
        llm_model=_config.extract.llm_model,
        max_retries=req.max_retries,
        mental_model=req.mental_model,
    )

    try:
        # Yield scraping progress events per URL
        total_urls = len(req.urls)
        scraped_data = []

        for i, url in enumerate(req.urls):
            # Emit scraping progress
            yield sse_event("progress", {
                "type": "progress",
                "data": {
                    "step": "scraping",
                    "url": url,
                    "current": i + 1,
                    "total": total_urls,
                },
            })

            # Scrape the URL
            try:
                page_data = await extractor.scraper.scrape(
                    url=url,
                    formats=[OutputFormat.MARKDOWN],
                    only_main_content=True,
                )
                if page_data and page_data.markdown:
                    scraped_data.append({
                        "url": url,
                        "title": page_data.metadata.get("title", "") if page_data.metadata else "",
                        "length": len(page_data.markdown),
                    })
            except Exception as e:
                logger.warning(f"Failed to scrape {url}: {text_of(e)}")

        # Now run extraction with all scraped content
        yield sse_event("progress", {
            "type": "progress",
            "data": {
                "step": "extracting",
                "message": "Running LLM extraction",
                "urls_scraped": len(scraped_data),
                "total_urls": total_urls,
            },
        })

        from .templates import get_template
        template = get_template(req.template) if req.template else None
        result = await extractor.extract(
            urls=req.urls,
            prompt=req.prompt,
            schema=req.schema_,
            system_prompt=req.system_prompt,
            output_format=req.format,
            template=template,
            examples=req.examples,
        )

        # Send final done event with the result
        yield sse_event("done", {"type": "done", "data": result})

    except Exception as e:
        logger.error(f"SSE extract stream error: {text_of(e)}", exc_info=True)
        yield sse_event("done", {"type": "done", "data": {"success": False, "status": "failed", "error": own_words(e)}})
