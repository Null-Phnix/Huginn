"""
Huginn background task runners and SSE streaming generators.

Moved from api.py during the v1.5 router split.  All functions access
shared state through get_state() instead of module-level globals.
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import AsyncIterator, Awaitable, Callable, Optional

from pydantic import BaseModel

from .batch import scrape_batch
from .crawler import Crawler, CrawlResult
from .errors import HuginnValueError
from .extractor import Extractor
from .job_store import INTERRUPTED
from .masking import GivenAddresses
from .models import CrawlRequest, DistillRequest, FlockRequest, ScrapeData
from .state import get_state
from .utils import scrape_options_kwargs, sse_event
from .web_address import own_words, own_words_and_place
from .webhook import fire_webhook_for_job

logger = logging.getLogger(__name__)


# ─── Starting and Ending Jobs ───────────────────────────────────────────────

async def _start_job(job_type: str, run: Callable, req: BaseModel) -> str:
    """Store a job, start it in the background and return its ID."""
    state = get_state()
    job_id = await state.job_store.create_job(
        job_type, req.model_dump(mode="json", exclude_none=True), ttl=state.config.server.job_ttl
    )
    state.crawl_tasks[job_id] = state.background.start(run(job_id, req))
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
    # First, because a job that is stopped without this was interrupted.
    await state.job_store.update_job(job_id, status="cancelled", error="Job cancelled")
    task = state.crawl_tasks.pop(job_id, None)
    if task:
        task.cancel()
    job = await state.job_store.get_job(job_id)
    return job["status"] if job else None


async def stop_jobs() -> None:
    """Interrupt the jobs that run, and give their webhooks time to be told."""
    state = get_state()
    for task in state.crawl_tasks.values():
        task.cancel()
    await state.background.end()


async def end_interrupted_jobs() -> None:
    """End the jobs that a crash cut off, and tell the webhooks of those made in the last 24 hours.

    Only for the start of the service.
    """
    state = get_state()
    yesterday = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    untold = 0
    for job in await state.job_store.fail_interrupted_jobs():
        if not job["webhook_url"]:
            continue
        if job["created_at"] < yesterday:
            untold += 1
            continue
        state.background.start(_tell_webhook(job["webhook_url"], job["id"]))
    if untold:
        logger.warning("%s interrupted jobs were too old to tell their webhooks", untold)


async def _run_job(job_id: str, req: BaseModel, work: Callable[[], Awaitable[dict]]) -> None:
    """Do the work of a job, store how it ended and tell the webhook.

    *work* returns what to store, as arguments of JobStore.update_job(). The secrets in the addresses of *req* are not stored.
    """
    state = get_state()
    job_store = state.job_store
    try:
        await job_store.update_job(job_id, status="running")
        end = await asyncio.to_thread(_without_secrets, req, await work())
        await job_store.update_job(job_id, **end)
    except asyncio.CancelledError:
        # Nothing changes for a job that was cancelled or deleted: that is stored already.
        await job_store.update_job(job_id, status="failed", error=INTERRUPTED)
    except Exception as e:
        logger.error("Job %s failed: %s", job_id, _for_log(req, e))
        await job_store.update_job(job_id, **_without_secrets(req, {"status": "failed", "error": own_words(e)}))
    finally:
        # From here on nobody can cancel it, so the webhook is always told.
        state.crawl_tasks.pop(job_id, None)
    if req.webhook_url:
        await _tell_webhook(req.webhook_url, job_id)


def _for_log(req: BaseModel, error: Exception) -> str:
    """The error and its place, without the secrets of the request."""
    return GivenAddresses.of_request(req.model_dump()).hide_in_log(own_words_and_place(error))


def _failure(req: BaseModel, error: Exception) -> dict:
    """The last event of a stream that failed, without the secrets of the request."""
    return {"success": False, "status": "failed", **_without_secrets(req, {"error": own_words(error)})}


def _without_secrets(req: BaseModel, end: dict) -> dict:
    """How a job ended, without the secrets of its request in its error and its result. The rest is Huginn's own."""
    given = GivenAddresses.of_request(req.model_dump())
    hide = {"error": given.hide_in_log, "job_result": given.hide_result}
    return {name: hide[name](value) if value and name in hide else value for name, value in end.items()}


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
    model.model_validate(request)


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
    await _run_job(job_id, req, lambda: _crawl(req))


async def _crawl(req: CrawlRequest) -> dict:
    result = await _read_site(req)
    job_result = {"pages": [page.model_dump(exclude_none=True) for page in result.pages]}
    if result.errors:
        job_result["errors"] = result.errors
    return {
        **_crawl_end(result),
        "job_result": job_result,
        "completed": result.completed,
        "total": result.total_discovered,
    }


async def _read_site(req: CrawlRequest, on_page: Optional[Callable[[ScrapeData], None]] = None) -> CrawlResult:
    """Crawl as the request says, and as the configuration says where the request is silent."""
    state = get_state()
    defaults = state.config.crawl
    page_options = scrape_options_kwargs(req.scrape_options)
    only_main_content = page_options.pop("only_main_content", True)
    timeout = page_options.pop("timeout", state.config.browser.navigation_timeout)
    crawler = Crawler(
        browser=state.browser,
        max_depth=defaults.max_depth if req.max_depth is None else req.max_depth,
        max_pages=req.limit or defaults.max_pages,
        concurrency=req.max_concurrency or defaults.concurrency,
        delay=defaults.delay_between_requests,
        allow_external=req.allow_external_links,
        allow_backward=req.allow_backward_crawling,
        include_paths=req.include_paths,
        exclude_paths=req.exclude_paths,
        ignore_robots=req.ignore_robots,
        scrape_kwargs=page_options,
    )
    try:
        return await crawler.crawl(
            start_url=req.url,
            scrape_formats=req.scrape_options.formats if req.scrape_options else None,
            only_main_content=only_main_content,
            timeout=timeout,
            on_page=on_page,
        )
    finally:
        await crawler.scraper.close()


async def run_distill(job_id: str, req: DistillRequest):
    """Background task for extract jobs."""
    await _run_job(job_id, req, lambda: _distill(req))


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


async def run_flock(job_id: str, req: FlockRequest):
    """Background task for batch scrape (flock) jobs."""
    await _run_job(job_id, req, lambda: _flock(req))


async def _flock(req: FlockRequest) -> dict:
    state = get_state()
    batch = await scrape_batch(req, state.browser, state.config)
    return {
        "status": "completed",
        "job_result": {"results": [item.model_dump() for item in batch.items], "partial": batch.partial},
        "completed": batch.succeeded,
        "total": len(batch.items),
    }


# ─── Streaming Generators ────────────────────────────────────────────────────

def stream_crawl(req: CrawlRequest) -> AsyncIterator[str]:
    """Server-sent events: a "document" for each page, then one "done"."""
    return _stream_crawl(
        req,
        write_page=lambda page: sse_event("document", {"type": "document", "data": page}),
        write_end=lambda end: sse_event("done", {"type": "done", "data": end}),
    )


def jsonl_stream_crawl(req: CrawlRequest) -> AsyncIterator[str]:
    """JSON Lines: one object for each page, then one of the type "__done__"."""
    return _stream_crawl(
        req,
        write_page=lambda page: json.dumps(page) + "\n",
        write_end=lambda end: json.dumps({"type": "__done__", **end}) + "\n",
    )


async def _stream_crawl(
    req: CrawlRequest, write_page: Callable[[dict], str], write_end: Callable[[dict], str]
) -> AsyncIterator[str]:
    """Give each page as it is read, and then how the crawl ended. A client that leaves ends the crawl."""
    pages: asyncio.Queue = asyncio.Queue()  # None after the last one.

    async def crawl() -> dict:
        try:
            result = await _read_site(req, on_page=pages.put_nowait)
        except Exception as e:
            logger.error("Stream crawl failed: %s", _for_log(req, e))
            return _failure(req, e)
        finally:
            pages.put_nowait(None)
        end = _without_secrets(req, _crawl_end(result))
        given = GivenAddresses.of_request(req.model_dump())
        return {
            "success": end["status"] == "completed",
            **end,
            "completed": result.completed,
            "total": result.total_discovered,
            "errors": [given.hide_in_log(error) for error in result.errors],
        }

    crawling = get_state().background.start(crawl())  # A stop of the service lets it close its pages.
    try:
        while (page := await pages.get()) is not None:
            yield write_page(page.model_dump(exclude_none=True))
        yield write_end(await crawling)
    finally:
        crawling.cancel()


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
        total_urls = len(req.urls)
        pages = []

        for i, url in enumerate(req.urls):
            yield sse_event("progress", {
                "type": "progress",
                "data": {
                    "step": "scraping",
                    "url": url,
                    "current": i + 1,
                    "total": total_urls,
                },
            })

            pages.append(await extractor.read_page(url))

        yield sse_event("progress", {
            "type": "progress",
            "data": {
                "step": "extracting",
                "message": "Running LLM extraction",
                "urls_scraped": sum(isinstance(page, ScrapeData) for page in pages),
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
            pages=pages,
        )

        yield sse_event("done", {"type": "done", "data": result})

    except Exception as e:
        logger.error("Stream extract failed: %s", _for_log(req, e))
        yield sse_event("done", {"type": "done", "data": _failure(req, e)})
