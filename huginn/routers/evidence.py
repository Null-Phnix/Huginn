"""Evidence endpoint: the passages of several pages that fit one question."""

from fastapi import APIRouter, Depends, Request

from .. import official
from ..browser_places import BrowserBusyError, shared_places
from ..config import HuginnConfig
from ..evidence import Candidate, gather, spread_over_sites
from ..models import (
    EvidenceRequest,
    EvidenceResponse,
    ScrapeRequest,
    ScrapeResponse,
    SearchOptions,
    SearchRequest,
    SkippedSource,
)
from ..state import limiter
from ..utils import get_proxy_provider
from ..web_address import web_parts, without_credentials
from .scrape import _do_scrape
from .search import _do_search

# Room to replace pages that cannot be read.
_SPARE_RESULTS = 3


def _may_go_around_the_browser(config: HuginnConfig) -> bool:
    """False when a proxy is set: every request then has to leave through it."""
    return get_proxy_provider(config).mode == "direct"


def create_evidence_router(config: HuginnConfig, verify_api_key) -> APIRouter:
    router = APIRouter()

    @router.post("/v1/evidence", response_model=EvidenceResponse, tags=["Research"])
    @limiter.limit("30/minute")
    async def evidence(request: Request, req: EvidenceRequest, auth=Depends(verify_api_key)):
        """Search, read the best pages, and return only the passages that fit.

        With *urls*, each of those pages is read and nothing is searched or
        replaced, so ``max_sources`` applies to a search only.
        No model is used, so the text is always quoted from the page.
        """
        broken: list[SkippedSource] = []  # Results of the search that nobody can open.
        search_cached = False
        if req.urls is not None:
            wanted = len(req.urls)
            searched = None
            candidates = [Candidate(url) for url in dict.fromkeys(req.urls)]
        else:
            wanted = req.max_sources
            searched = "web"
            found = await _do_search(
                SearchRequest(
                    query=req.query,
                    limit=wanted * _SPARE_RESULTS,
                    scrape_results=False,
                    search_options=SearchOptions(engine=req.engine),
                )
            )
            search_cached = bool(found.metadata and found.metadata.cached)
            results = [item.metadata or {} for item in found.data or []]
            candidates = [
                Candidate(r["url"], r["title"] if isinstance(r.get("title"), str) else "")
                for r in results
                if web_parts(r.get("url"))
            ]
            error, code = "No search engine gave results that fit the question", "no_fitting_results"
            unusable = bool(results) and not candidates
            broken = [
                SkippedSource(url=without_credentials(r["url"]), reason="It is not a usable web address")
                for r in results
                if isinstance(r.get("url"), str) and not web_parts(r["url"])
            ]
            if unusable:
                error, code = "The search gave only results without a usable address", "search_failed"
            if not found.success:
                error, code = found.error or "The search failed", found.error_code
            # Passages from pages about something else would read like evidence.
            if not candidates or not found.success or (found.metadata and found.metadata.low_relevance):
                candidates = []
                if _may_go_around_the_browser(config):
                    try:
                        searched = "official_sources"
                        hits = await official.search(req.query)
                        candidates = [Candidate(hit.url, hit.title) for hit in hits]
                        error += ". The official sources have none either"
                    except official.NothingToSearchError as exc:
                        searched = "web"
                        error += f". {exc}"
                    except official.OfficialSourceError as exc:
                        error += f". {exc}"
                        code = code if unusable or not found.success else "official_sources_unavailable"
                else:
                    error += ". The official sources are not searched when a proxy is set"
            if not candidates:
                return EvidenceResponse(
                    success=False,
                    query=req.query,
                    skipped=broken,
                    error=error,
                    error_code=code,
                    retry_after_seconds=found.retry_after_seconds,
                    searched=searched,
                    search_cached=search_cached,
                )
            candidates = spread_over_sites(candidates)

        async def fetch(url: str) -> ScrapeResponse:
            page = ScrapeRequest(
                url=url,
                query=req.query,
                max_chars=req.chars_per_source,
                timeout=req.timeout_per_page,
                max_retries=0,
            )
            return await _do_scrape(request, page, config)

        with shared_places() as reader:
            sources, skipped = await gather(candidates, fetch, wanted, distinct=req.urls is None)
        skipped = broken + skipped
        if not sources:
            error, code = "None of the pages gave evidence for this question", "no_evidence"
            if reader.refused:
                error, code = "Huginn's own browser was full, so not every page was read. Try again soon", "browser_busy"
            return EvidenceResponse(
                success=False,
                query=req.query,
                skipped=skipped,
                error=error,
                error_code=code,
                retry_after_seconds=BrowserBusyError.retry_after if reader.refused else None,
                searched=searched,
                search_cached=search_cached,
            )
        return EvidenceResponse(
            success=True,
            query=req.query,
            sources=sources,
            skipped=skipped,
            searched=searched,
            search_cached=search_cached,
        )

    return router
