"""Evidence endpoint: the passages of several pages that fit one question."""

from dataclasses import dataclass, field
from typing import Any, Optional

from fastapi import APIRouter, Depends, Request

from .. import official
from ..browser_places import BrowserBusyError, shared_places
from ..config import HuginnConfig
from ..evidence import (
    MAX_PER_SITE,
    Candidate,
    gather,
    note_timeout,
    spread_over_sites,
    without_slow_pages,
)
from ..models import (
    ErrorCode,
    EvidenceRequest,
    EvidenceResponse,
    ScrapeRequest,
    ScrapeResponse,
    SearchOptions,
    SearchRequest,
    SearchResponse,
    SkippedSource,
)
from ..state import limiter
from ..utils import get_proxy_provider
from ..web_address import own_words, web_parts, without_credentials
from .caller import while_caller_waits
from .scrape import _do_scrape
from .search import _do_search

# Room to replace pages that cannot be read.
_SPARE_RESULTS = 3


def _may_go_around_the_browser(config: HuginnConfig) -> bool:
    """False when a proxy is set: every request then has to leave through it."""
    return get_proxy_provider(config).mode == "direct"


@dataclass
class _Pages:
    """The pages to read for a question, or why there are none."""

    candidates: list[Candidate]
    searched: Optional[str] = None
    not_read: list[SkippedSource] = field(default_factory=list)  # Results of the search that were left out.
    warnings: list[str] = field(default_factory=list)
    per_site: int = MAX_PER_SITE
    cached: bool = False
    error: Optional[str] = None
    error_code: Optional[str] = None
    retry_after: Optional[int] = None


async def _find_pages(req: EvidenceRequest, config: HuginnConfig) -> _Pages:
    """Pages from a web search, or from the official sources when it gave none that fit."""
    found = await _do_search(
        SearchRequest(
            query=req.query,
            limit=req.max_sources * _SPARE_RESULTS,
            scrape_results=False,
            search_options=SearchOptions(engine=req.engine),
        )
    )
    pages = _from_search(found)
    if not pages.candidates:
        if _may_go_around_the_browser(config):
            await _ask_official_sources(req.query, pages)
        else:
            pages.error = f"{pages.error}. The official sources are not searched when a proxy is set"
    pages.candidates = spread_over_sites(pages.candidates, pages.per_site)
    return pages


def _from_search(found: SearchResponse) -> _Pages:
    results = [item.metadata or {} for item in found.data or []]
    pages = _Pages(
        [
            Candidate(r["url"], r["title"] if isinstance(r.get("title"), str) else "")
            for r in results
            if web_parts(r.get("url")) and r.get("fit") != "none"
        ],
        searched="web",
        not_read=[
            SkippedSource(url=without_credentials(r["url"]), reason=reason)
            for r in results
            if isinstance(r.get("url"), str) and (reason := _why_not_read(r))
        ],
        cached=bool(found.metadata and found.metadata.cached),
        retry_after=found.retry_after_seconds,
    )
    if not found.success:
        pages.error, pages.error_code = found.error or "The search failed", found.error_code
    elif results and not any(web_parts(r.get("url")) for r in results):
        pages.error, pages.error_code = "The search gave only results without a usable address", "search_failed"
    elif not pages.candidates or (found.metadata and found.metadata.low_relevance):
        pages.error, pages.error_code = "No search engine gave results that fit the question", "no_fitting_results"
    if pages.error:
        pages.candidates = []  # Passages from pages about something else would read like evidence.
    return pages


def _why_not_read(result: dict[str, Any]) -> Optional[str]:
    if not web_parts(result["url"]):
        return "It is not a usable web address"
    if result.get("fit") == "none":
        return "Its title and snippet share no word with the question"
    return None


async def _ask_official_sources(question: str, pages: _Pages) -> None:
    """Fill *pages* from the official sources, or add to its error why they did not help."""
    try:
        found = await official.search(question)
    except official.NothingToSearchError as exc:
        pages.error = f"{pages.error}. {own_words(exc)}"
        return
    except official.OfficialSourceError as exc:
        pages.error = f"{pages.error}. {own_words(exc)}"
        if pages.error_code == "no_fitting_results":
            pages.error_code = "official_sources_unavailable"
    else:
        pages.candidates = [Candidate(hit.url, hit.title, hit.names) for hit in found.hits]
        pages.per_site = MAX_PER_SITE + len(found.names)  # The page about a name is no second opinion.
        pages.warnings = [f"An official source was left out. {failed}" for failed in found.failed]
        if found.hits:
            pages.warnings.insert(0, _not_from_the_web(pages, found.searched))
        else:
            pages.error = f"{pages.error}. The official sources have none either"
    pages.searched = "official_sources"


def _not_from_the_web(pages: _Pages, searched: tuple[str, ...]) -> str:
    """What a reader has to know about pages that no web search chose."""
    found_nothing = pages.error_code == "no_fitting_results"
    reason = "The web search found no page that fits" if found_nothing else "Web search is not available right now"
    warning = f"{reason}. Searched instead: {', '.join(searched)}. Better pages may exist."
    if pages.retry_after:
        warning += f" Web search can be tried again in {pages.retry_after} seconds."
    return warning


def _answer(req: EvidenceRequest, pages: _Pages, **fields: Any) -> EvidenceResponse:
    return EvidenceResponse(
        query=req.query, searched=pages.searched, search_cached=pages.cached, warnings=pages.warnings, **fields
    )


def _no_evidence(req: EvidenceRequest, pages: _Pages, skipped: list[SkippedSource], browser_was_full: bool) -> EvidenceResponse:
    error, code = "None of the pages gave evidence for this question", "no_evidence"
    if browser_was_full:
        error, code = "Huginn's own browser was full, so not every page was read. Try again soon", "browser_busy"
    return _answer(
        req,
        pages,
        success=False,
        skipped=skipped,
        error=error,
        error_code=code,
        retry_after_seconds=BrowserBusyError.retry_after if browser_was_full else None,
    )


def create_evidence_router(config: HuginnConfig, verify_api_key) -> APIRouter:
    router = APIRouter()

    @router.post("/v1/evidence", response_model=EvidenceResponse, tags=["Research"])
    @limiter.limit("30/minute")
    async def evidence(request: Request, req: EvidenceRequest, auth=Depends(verify_api_key)):
        """Search, read the best pages, and return what stands first and the passages that fit.

        With *urls*, each of those pages is read and nothing is searched or
        replaced, so ``max_sources`` applies to a search only. A page that a
        search found and that just timed out is left out for three minutes,
        unless this request gives it more time. ``skipped`` names it.
        No model is used, so the text is always quoted from the page, without the
        addresses of its links and images.
        """
        if req.urls is not None:
            wanted, pages = len(req.urls), _Pages([Candidate(url) for url in dict.fromkeys(req.urls)])
        else:
            wanted, pages = req.max_sources, await while_caller_waits(request, _find_pages(req, config))
            if not pages.candidates:
                return _answer(
                    req,
                    pages,
                    success=False,
                    skipped=pages.not_read,
                    error=pages.error,
                    error_code=pages.error_code,
                    retry_after_seconds=pages.retry_after,
                )
            pages.candidates, too_slow = without_slow_pages(pages.candidates, req.timeout_per_page)
            pages.not_read += too_slow

        async def fetch(url: str) -> ScrapeResponse:
            page = ScrapeRequest(
                url=url,
                query=req.query,
                max_chars=req.chars_per_source,
                link_text_only=True,
                timeout=req.timeout_per_page,
                max_retries=0,
            )
            answer = await _do_scrape(page, config)
            if answer.error_code == ErrorCode.TIMEOUT and answer._site_was_asked:
                note_timeout(url, req.timeout_per_page)
            return answer

        per_site = pages.per_site if req.urls is None else None
        with shared_places() as reader:
            # The check is not in fetch(): a slow page that gather() leaves running is for the next caller.
            sources, skipped = await while_caller_waits(
                request, gather(pages.candidates, fetch, wanted, per_site=per_site)
            )
        skipped = pages.not_read + skipped
        if not sources:
            return _no_evidence(req, pages, skipped, reader.refused)
        return _answer(
            req, pages, success=True, sources=sources, skipped=skipped, retry_after_seconds=pages.retry_after
        )

    return router
